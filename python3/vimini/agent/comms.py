import os
import queue
import threading
import time
import logging
from vimini.common.backends.base import TokenUsage, estimate_tokens_from_chars

logger = logging.getLogger("vimini_agent")


def empty_usage_totals():
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "thought_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "total_tokens": 0,
        "estimated_calls": 0,
    }


def normalize_usage_dict(usage):
    if usage is None:
        return None
    if isinstance(usage, TokenUsage):
        return usage.to_dict()
    if isinstance(usage, dict):
        return {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "thought_tokens": int(usage.get("thought_tokens") or 0),
            "cache_read_tokens": int(usage.get("cache_read_tokens") or 0),
            "cache_creation_tokens": int(usage.get("cache_creation_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
            "estimated": bool(usage.get("estimated", False)),
        }
    return None


def build_estimated_usage(input_chars=0, output_chars=0, thought_chars=0):
    in_tok = estimate_tokens_from_chars(input_chars)
    out_tok = estimate_tokens_from_chars(output_chars)
    thought_tok = estimate_tokens_from_chars(thought_chars)
    return TokenUsage(
        input_tokens=in_tok,
        output_tokens=out_tok,
        thought_tokens=thought_tok,
        total_tokens=in_tok + out_tok + thought_tok,
        estimated=True,
    )


class CommSession(threading.Thread):
    def __init__(self, req_id, result_queue, agent_config=None, request=None):
        super().__init__(daemon=True)
        self.req_id = req_id
        self.result_queue = result_queue
        self.agent_config = dict(agent_config) if isinstance(agent_config, dict) else {}
        self.request = request
        self.cmd_queue = queue.Queue()
        self.running = True
        self.method = None

        now = time.time()
        self._telemetry_lock = threading.Lock()
        self.created_at = now
        self.last_activity_at = now
        self.state = "starting"
        self.state_detail = ""
        self.state_since = now
        self.backend_name = str(self.agent_config.get("backend") or "")
        self.model_name = str(self.agent_config.get("model") or "")
        self.project_root = (
            request.get("project_root") if isinstance(request, dict) else None
        )
        self.total_usage = empty_usage_totals()
        self.last_usage = None
        self.api_calls = 0
        self.error_count = 0
        self.last_response_duration = None
        self.last_ttft = None
        self.last_tokens_per_sec = None
        self.tool_calls_total = 0
        self.tool_calls_approved = 0
        self.tool_calls_denied = 0
        self.tool_calls_failed = 0
        self.last_tool = None
        self._final_status = "completed"
        self._on_usage_recorded = None
        self._on_session_finished = None
        self._finished_notified = False

    def set_state(self, state, detail=""):
        now = time.time()
        with self._telemetry_lock:
            if state != self.state or detail != self.state_detail:
                self.state = state
                self.state_detail = str(detail or "")
                self.state_since = now
            self.last_activity_at = now

    def touch_activity(self):
        with self._telemetry_lock:
            self.last_activity_at = time.time()

    def record_usage(self, usage, duration=None, ttft=None):
        usage_dict = normalize_usage_dict(usage)
        now = time.time()
        cb = None
        with self._telemetry_lock:
            self.api_calls += 1
            self.last_activity_at = now
            if duration is not None and duration >= 0:
                self.last_response_duration = round(float(duration), 3)
            if ttft is not None and ttft >= 0:
                self.last_ttft = round(float(ttft), 3)
            if usage_dict is not None:
                self.last_usage = dict(usage_dict)
                self.total_usage["input_tokens"] += usage_dict["input_tokens"]
                self.total_usage["output_tokens"] += usage_dict["output_tokens"]
                self.total_usage["thought_tokens"] += usage_dict["thought_tokens"]
                self.total_usage["cache_read_tokens"] += usage_dict["cache_read_tokens"]
                self.total_usage["cache_creation_tokens"] += usage_dict[
                    "cache_creation_tokens"
                ]
                self.total_usage["total_tokens"] += usage_dict["total_tokens"]
                if usage_dict.get("estimated"):
                    self.total_usage["estimated_calls"] += 1
                gen_tokens = usage_dict["output_tokens"] + usage_dict["thought_tokens"]
                if duration is not None and duration > 0 and gen_tokens > 0:
                    gen_window = (
                        max(0.05, duration - ttft)
                        if ttft is not None and duration > ttft
                        else duration
                    )
                    self.last_tokens_per_sec = round(gen_tokens / gen_window, 1)
                else:
                    self.last_tokens_per_sec = None
                cb = self._on_usage_recorded

        if cb is not None and usage_dict is not None:
            try:
                cb(usage_dict)
            except Exception:
                pass

    def record_tool_call(self, tool_name, outcome="ok"):
        now = time.time()
        with self._telemetry_lock:
            self.tool_calls_total += 1
            self.last_tool = str(tool_name or "")
            if outcome == "approved" or outcome == "ok":
                self.tool_calls_approved += 1
            elif outcome == "denied":
                self.tool_calls_denied += 1
            elif outcome == "failed":
                self.tool_calls_failed += 1
            self.last_activity_at = now

    def record_error(self):
        now = time.time()
        with self._telemetry_lock:
            self.error_count += 1
            self.last_activity_at = now

    def get_status_snapshot(self):
        with self._telemetry_lock:
            project_name = (
                os.path.basename(self.project_root.rstrip(os.sep))
                if self.project_root
                else ""
            )
            return {
                "id": str(self.req_id),
                "method": self.method or "unknown",
                "backend": self.backend_name,
                "model": self.model_name,
                "project_root": self.project_root or "",
                "project_name": project_name,
                "state": self.state,
                "state_detail": self.state_detail,
                "state_since": self.state_since,
                "created_at": self.created_at,
                "last_activity_at": self.last_activity_at,
                "api_calls": self.api_calls,
                "error_count": self.error_count,
                "total_usage": dict(self.total_usage),
                "last_usage": dict(self.last_usage) if self.last_usage else None,
                "last_response_duration": self.last_response_duration,
                "last_ttft": self.last_ttft,
                "last_tokens_per_sec": self.last_tokens_per_sec,
                "tool_calls": {
                    "total": self.tool_calls_total,
                    "approved": self.tool_calls_approved,
                    "denied": self.tool_calls_denied,
                    "failed": self.tool_calls_failed,
                    "last_tool": self.last_tool,
                },
            }

    def _notify_finished(self):
        cb = None
        summary = None
        with self._telemetry_lock:
            if self._finished_notified:
                return
            self._finished_notified = True
            cb = self._on_session_finished
            if cb is not None:
                now = time.time()
                summary = {
                    "id": str(self.req_id),
                    "method": self.method or "unknown",
                    "status": self._final_status,
                    "duration": round(max(0.0, now - self.created_at), 3),
                    "finished_at": now,
                    "usage": dict(self.total_usage),
                    "backend": self.backend_name,
                    "model": self.model_name,
                    "detail": self.state_detail or "",
                }
        if cb is not None and summary is not None:
            try:
                cb(summary)
            except Exception:
                pass

    def post_cmd(self, req_id, params, conn):
        self.cmd_queue.put((req_id, params, conn))

    def send_message(self, req_id, conn, result=None, error=None):
        payload = {"id": req_id, "jsonrpc": "2.0", "method": self.method}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        response = [0, payload]
        self.result_queue.put((conn, response))

    def send_response(self, req_id, conn, result=None, error=None):
        self.send_message(req_id, conn, result=result, error=error)

    def run(self):
        try:
            while self.running:
                try:
                    cmd_item = self.cmd_queue.get(timeout=1.0)
                    if isinstance(cmd_item, tuple) and len(cmd_item) == 3:
                        req_id, params, conn = cmd_item
                    else:
                        params, conn = cmd_item
                        req_id = self.req_id
                    self._process_command(req_id, params, conn)
                except queue.Empty:
                    continue
                except Exception as e:
                    logger.error(
                        f"Error processing command in session {self.req_id}: {e}",
                        exc_info=True,
                    )
                    self.record_error()
                    self.set_state("error", str(e)[:80])
                    try:
                        self.send_response(
                            req_id, conn, result={"status": "error", "error": str(e)}
                        )
                    except Exception:
                        pass
        finally:
            self._notify_finished()

    def _process_command(self, req_id, params, conn):
        raise NotImplementedError("Subclasses must implement _process_command")
