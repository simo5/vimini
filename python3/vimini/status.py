import json
import os
import re
import time
import vim
from vimini import util, handler as handler_mod
from vimini.handler import BaseChannelHandler, register_handler

STATUS_BUFFER_NAME = "Vimini Status"
STATUS_REQUEST_ID = "status"
_IN_FLIGHT_TIMEOUT_SECONDS = 5.0

_STATUS_IN_FLIGHT_SINCE = None
_LAST_AGENT_SNAPSHOT = None
_LAST_STATUS_ERROR = None
_LINE_JOB_MAP = {}


def reset_status_state():
    """Resets cached status monitor state (useful for reload and tests)."""
    global \
        _STATUS_IN_FLIGHT_SINCE, \
        _LAST_AGENT_SNAPSHOT, \
        _LAST_STATUS_ERROR, \
        _LINE_JOB_MAP
    _STATUS_IN_FLIGHT_SINCE = None
    _LAST_AGENT_SNAPSHOT = None
    _LAST_STATUS_ERROR = None
    _LINE_JOB_MAP = {}


def _to_int(value, default=0):
    """Safely coerces a value (including Vim-stringified numbers) to int."""
    if value is None or isinstance(value, bool):
        return int(value) if isinstance(value, bool) else default
    try:
        return int(value)
    except (ValueError, TypeError):
        try:
            return int(float(value))
        except (ValueError, TypeError):
            return default


def _to_float(value, default=None):
    """Safely coerces a value (including Vim-stringified floats) to float."""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


def _to_bool(value):
    """Safely coerces a value (including Vim-stringified booleans) to bool."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "v:true", "yes", "on")
    return bool(value)


def format_tokens(count, estimated=False):
    """Formats a token count compactly (e.g., 850, 48.2k, 1.2M)."""
    try:
        n = int(count or 0)
    except (ValueError, TypeError):
        n = 0
    if n <= 0:
        return "0"
    prefix = "~" if estimated else ""
    if n >= 1_000_000:
        return f"{prefix}{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{prefix}{n / 1_000:.1f}k"
    return f"{prefix}{n}"


def format_bytes(num_bytes):
    """Formats byte/character counts into human-readable units."""
    try:
        n = int(num_bytes or 0)
    except (ValueError, TypeError):
        n = 0
    if n <= 0:
        return "0 B"
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def format_duration(seconds):
    """Formats an elapsed duration in seconds cleanly."""
    if seconds is None:
        return "-"
    try:
        sec = float(seconds)
    except (ValueError, TypeError):
        return "-"
    if sec < 0:
        sec = 0.0
    if sec < 1.0:
        return f"{int(round(sec * 1000))}ms"
    if sec < 60.0:
        return f"{sec:.1f}s"
    total_sec = int(sec)
    hours, rem = divmod(total_sec, 3600)
    minutes, rem_sec = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {rem_sec}s"


def format_age(timestamp, now=None):
    """Formats a unix timestamp relative to now (e.g., '12s ago', '2m ago')."""
    if not timestamp:
        return "-"
    if now is None:
        now = time.time()
    try:
        delta = max(0.0, float(now) - float(timestamp))
    except (ValueError, TypeError):
        return "-"
    if delta < 2.0:
        return "just now"
    if delta < 60.0:
        return f"{int(delta)}s ago"
    total_sec = int(delta)
    hours, rem = divmod(total_sec, 3600)
    minutes, _ = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes}m ago"
    return f"{minutes}m ago"


def format_cache_ratio(cache_read, total_input):
    """Returns formatted cache hit percentage string or None if inapplicable."""
    try:
        cr = int(cache_read or 0)
        ti = int(total_input or 0)
    except (ValueError, TypeError):
        return None
    if ti <= 0 or cr <= 0:
        return None
    pct = min(100.0, (cr / ti) * 100.0)
    return f"{pct:.1f}%"


def get_channel_status():
    """Returns the current Vim agent channel status string."""
    try:
        has_chan = vim.eval(
            "exists('g:vimini_channel') && type(g:vimini_channel) == v:t_channel"
        )
        if not has_chan or str(has_chan) in ("0", "False", ""):
            return "closed"
        status = vim.eval("ch_status(g:vimini_channel)")
        return util.to_str(status) or "unknown"
    except Exception:
        return "unavailable"


def _find_status_buffer():
    for b in vim.buffers:
        if b.name and os.path.basename(b.name) == STATUS_BUFFER_NAME:
            return b
    return None


def _collect_client_state():
    """Collects client-side Vim state to merge with the agent telemetry snapshot."""
    from vimini.common.config import get_global_config, get_default_backend

    try:
        cfg = get_global_config()
        backend_name = util._BACKEND or get_default_backend(cfg)
        b_cfg = cfg.get("backends", {}).get(backend_name, {})
        api_type = b_cfg.get("api", "genai")
        default_url = (
            "https://generativelanguage.googleapis.com"
            if api_type == "genai"
            else "https://api.anthropic.com"
            if api_type == "anthropic"
            else "N/A"
        )
        endpoint = b_cfg.get("base_url") or default_url
    except Exception:
        backend_name = util._BACKEND or "Gemini"
        api_type = "genai"
        endpoint = "N/A"

    job_buffers = {}
    try:
        for buf in vim.buffers:
            try:
                bid = buf.vars.get("vimini_job_id")
                if bid is not None:
                    job_buffers[util.to_str(bid)] = buf.number
            except Exception:
                pass
    except Exception:
        pass

    legacy_jobs = []
    for job_id, callbacks in list(util._ACTIVE_JOBS.items()):
        legacy_jobs.append(
            {
                "id": str(job_id),
                "name": util._JOB_NAMES.get(job_id, "Unknown"),
                "status": callbacks.get("status_message", "Running..."),
            }
        )

    active_handlers = []
    for req_id, h in handler_mod.get_all_handlers().items():
        if req_id in (STATUS_REQUEST_ID, "setup"):
            continue
        active_handlers.append(
            {
                "id": str(req_id),
                "type": type(h).__name__,
                "bufnr": job_buffers.get(str(req_id)),
            }
        )

    return {
        "channel_status": get_channel_status(),
        "backend": backend_name,
        "api_type": api_type,
        "endpoint": endpoint,
        "model": util._MODEL or "default",
        "job_buffers": job_buffers,
        "legacy_jobs": legacy_jobs,
        "active_handlers": active_handlers,
    }


def _format_state_label(session, now):
    state = session.get("state") or "unknown"
    detail = session.get("state_detail") or ""
    state_since = _to_float(session.get("state_since"))
    last_activity = session.get("last_activity_at")

    if state == "idle":
        return f"idle ({format_age(last_activity, now=now)})"
    if state in ("waiting_approval", "running_tool") and detail:
        elapsed = max(0.0, now - state_since) if state_since is not None else None
        if elapsed is not None and elapsed >= 1.0:
            return f"{state}: {detail} ({format_duration(elapsed)})"
        return f"{state}: {detail}"
    if detail and state == "error":
        return f"error: {detail}"
    if state_since is not None and state not in ("completed", "terminated"):
        elapsed = max(0.0, now - state_since)
        if elapsed >= 1.0:
            return f"{state} ({format_duration(elapsed)})"
    return state


def build_status_lines(
    agent_snapshot=None, client_state=None, error_msg=None, now=None
):
    """
    Pure rendering function that merges agent telemetry and client state into
    display lines and a 1-based line-to-job-id map for <CR> navigation.
    """
    if now is None:
        now = time.time()
    client = client_state or {}
    job_buffers = client.get("job_buffers") or {}
    channel_status = client.get("channel_status", "unknown")
    backend_name = client.get("backend", "Gemini")
    api_type = client.get("api_type", "genai")
    endpoint = client.get("endpoint", "N/A")
    model = client.get("model", "default")

    lines = []
    line_job_map = {}

    def add(text, job_id=None):
        lines.append(text)
        if job_id is not None:
            line_job_map[len(lines)] = str(job_id)

    title_left = STATUS_BUFFER_NAME
    title_right = "[r: refresh | <CR>: jump | q: close]"
    pad = max(2, 77 - len(title_left) - len(title_right))
    add(f"{title_left}{' ' * pad}{title_right}")
    add("=" * 77)

    if agent_snapshot and isinstance(agent_snapshot, dict):
        pid = agent_snapshot.get("pid", "?")
        uptime_str = format_duration(agent_snapshot.get("uptime", 0))
        clients_cnt = _to_int(agent_snapshot.get("connected_clients"), default=0)
        clients_part = f", clients: {clients_cnt}" if clients_cnt else ""
        add(
            f"Agent:    running (PID {pid}, uptime {uptime_str}{clients_part}) | Channel: {channel_status}"
        )
    else:
        agent_note = (
            "disconnected" if channel_status != "open" else "waiting for telemetry..."
        )
        add(f"Agent:    {agent_note} | Channel: {channel_status}")

    backend_line = f"Backend:  {backend_name} ({api_type}) | Model: {model}"
    if agent_snapshot and isinstance(agent_snapshot.get("agent_config"), dict):
        ag_cfg = agent_snapshot["agent_config"]
        ag_backend = ag_cfg.get("backend")
        ag_model = ag_cfg.get("model")
        if (ag_backend and ag_backend != backend_name) or (
            ag_model and ag_model != model
        ):
            backend_line += f"  [agent: {ag_backend or '?'} / {ag_model or '?'}]"
    add(backend_line)
    add(f"Endpoint: {endpoint}")

    if agent_snapshot and isinstance(agent_snapshot.get("totals"), dict):
        totals = agent_snapshot["totals"]
        reqs = _to_int(totals.get("requests", 0))
        in_tok = _to_int(totals.get("input_tokens", 0))
        out_tok = _to_int(totals.get("output_tokens", 0))
        thk_tok = _to_int(totals.get("thought_tokens", 0))
        cache_r = _to_int(totals.get("cache_read_tokens", 0))
        cache_w = _to_int(totals.get("cache_creation_tokens", 0))
        errs = _to_int(totals.get("errors", 0))

        in_part = f"In: {format_tokens(in_tok)}"
        ratio = format_cache_ratio(cache_r, in_tok)
        if cache_r > 0:
            cache_bits = f"Cache R: {format_tokens(cache_r)}"
            if ratio:
                cache_bits += f" ({ratio})"
            if cache_w > 0:
                cache_bits += f", W: {format_tokens(cache_w)}"
            in_part += f" [{cache_bits}]"
        elif cache_w > 0:
            in_part += f" [Cache W: {format_tokens(cache_w)}]"

        totals_parts = [f"{reqs} reqs", in_part, f"Out: {format_tokens(out_tok)}"]
        if thk_tok > 0:
            totals_parts.append(f"Thought: {format_tokens(thk_tok)}")
        totals_parts.append(f"Err: {errs}")
        add("Totals:   " + " | ".join(totals_parts))

    caches = (
        agent_snapshot.get("caches", {}) if isinstance(agent_snapshot, dict) else {}
    )
    proj_cache = caches.get("project_config") if isinstance(caches, dict) else None
    if isinstance(proj_cache, dict) and proj_cache:
        d_cnt = proj_cache.get("data_cache_entries", 0)
        p_cnt = proj_cache.get("path_cache_entries", 0)
        m_cnt = proj_cache.get("max_entries", 0)
        add(f"Caches:   project config ({d_cnt}/{m_cnt} files, {p_cnt}/{m_cnt} paths)")

    if error_msg:
        add(f"Warning:  {error_msg}")

    # Partition sessions
    sessions = (
        agent_snapshot.get("sessions", []) if isinstance(agent_snapshot, dict) else []
    )
    chat_sessions = [s for s in sessions if s.get("method") == "chat"]
    other_sessions = [s for s in sessions if s.get("method") != "chat"]
    active_requests = (
        agent_snapshot.get("active_requests", [])
        if isinstance(agent_snapshot, dict)
        else []
    )
    legacy_jobs = client.get("legacy_jobs") or []
    recent_jobs = (
        agent_snapshot.get("recent_jobs", [])
        if isinstance(agent_snapshot, dict)
        else []
    )

    # --- Chat Sessions ---
    add("")
    add(f"Active Chat Sessions ({len(chat_sessions)})")
    add("-" * 77)
    if not chat_sessions:
        add("  No active chat sessions.")
    else:
        for s in chat_sessions:
            sid = str(s.get("id", "?"))
            proj = s.get("project_name") or "default"
            state_lbl = _format_state_label(s, now)
            s_backend = s.get("backend") or backend_name
            s_model = s.get("model") or model
            s_mode = s.get("session_mode")
            mode_part = f" [{s_mode}]" if s_mode else ""
            bufnr = job_buffers.get(sid)
            buf_part = f" | Buf #{bufnr}" if bufnr is not None else ""
            add(
                f"[{sid}] Chat ({proj}) — {state_lbl} | {s_backend} / {s_model}{mode_part}{buf_part}",
                job_id=sid,
            )

            # Context & history line
            last_u = s.get("last_usage") or {}
            tot_u = s.get("total_usage") or {}
            est_calls = _to_int(tot_u.get("estimated_calls", 0))
            api_calls = _to_int(s.get("api_calls", 0))
            est_last = _to_bool(last_u.get("estimated"))
            est_tot = est_calls > 0 and (est_calls == api_calls)
            ctx_tok = _to_int(last_u.get("input_tokens", 0))
            hist = s.get("history") or {}
            hist_msgs = _to_int(hist.get("message_count", 0))
            hist_chars = _to_int(hist.get("approx_chars", 0))
            turns = _to_int(s.get("user_turns", 0))
            sys_chars = _to_int(s.get("system_prompt_chars", 0))
            tool_cnt = _to_int(s.get("tool_count", 0))

            ctx_parts = [
                f"{format_tokens(ctx_tok, estimated=est_last)} tok (last prompt)",
                f"History: {hist_msgs} msgs ({format_bytes(hist_chars)})",
                f"{turns} turns ({api_calls} API calls)",
            ]
            if sys_chars > 0 or tool_cnt > 0:
                ctx_parts.append(f"Sys: {format_bytes(sys_chars)} / {tool_cnt} tools")
            add("    Context:  " + " | ".join(ctx_parts), job_id=sid)

            # Tokens & cache line
            tot_in = _to_int(tot_u.get("input_tokens", 0))
            tok_parts = [f"In {format_tokens(tot_in, estimated=est_tot)}"]
            cr = _to_int(tot_u.get("cache_read_tokens", 0))
            cw = _to_int(tot_u.get("cache_creation_tokens", 0))
            c_ratio = format_cache_ratio(cr, tot_in)
            if cr > 0 or cw > 0:
                c_str = f"Cache R {format_tokens(cr)}"
                if c_ratio:
                    c_str += f" ({c_ratio})"
                if cw > 0:
                    c_str += f" / W {format_tokens(cw)}"
                tok_parts.append(c_str)
            tok_parts.append(
                f"Out {format_tokens(tot_u.get('output_tokens', 0), estimated=est_tot)}"
            )
            tot_thought = _to_int(tot_u.get("thought_tokens", 0))
            if tot_thought > 0:
                tok_parts.append(
                    f"Thought {format_tokens(tot_thought, estimated=est_tot)}"
                )
            add("    Tokens:   " + " | ".join(tok_parts), job_id=sid)

            # Tools & performance line
            tc = s.get("tool_calls") or {}
            tc_total = _to_int(tc.get("total", 0))
            tc_ok = _to_int(tc.get("approved", 0))
            tc_denied = _to_int(tc.get("denied", 0))
            tc_failed = _to_int(tc.get("failed", 0))
            last_tool = tc.get("last_tool")

            perf_parts = []
            if tc_total > 0:
                breakdown = [f"{tc_ok} ok"]
                if tc_denied:
                    breakdown.append(f"{tc_denied} denied")
                if tc_failed:
                    breakdown.append(f"{tc_failed} failed")
                tool_str = f"{tc_total} calls ({', '.join(breakdown)})"
                if last_tool:
                    tool_str += f", last: {last_tool}"
                perf_parts.append(tool_str)
            else:
                perf_parts.append("0 calls")

            dur = _to_float(s.get("last_response_duration"))
            ttft = _to_float(s.get("last_ttft"))
            tps = _to_float(s.get("last_tokens_per_sec"))
            if dur is not None:
                timing_extras = []
                if ttft is not None:
                    timing_extras.append(f"TTFT {format_duration(ttft)}")
                if tps is not None:
                    timing_extras.append(f"{tps} tok/s")
                timing_str = f"Last resp: {format_duration(dur)}"
                if timing_extras:
                    timing_str += f" ({', '.join(timing_extras)})"
                perf_parts.append(timing_str)

            err_cnt = _to_int(s.get("error_count", 0))
            if err_cnt > 0:
                perf_parts.append(f"Errors: {err_cnt}")

            add("    Tools:    " + " | ".join(perf_parts), job_id=sid)

    # --- Other Active Jobs ---
    total_active_jobs = len(other_sessions) + len(active_requests) + len(legacy_jobs)
    add("")
    add(f"Active Jobs ({total_active_jobs})")
    add("-" * 77)
    if total_active_jobs == 0:
        add("  No active background jobs.")
    else:
        for s in other_sessions:
            sid = str(s.get("id", "?"))
            method = s.get("method", "job")
            state_lbl = _format_state_label(s, now)
            bufnr = job_buffers.get(sid)
            buf_part = f" | Buf #{bufnr}" if bufnr is not None else ""
            created_at = _to_float(s.get("created_at"), default=now)
            elapsed = format_duration(max(0.0, now - created_at))
            tot_u = s.get("total_usage") or {}

            if method == "review":
                mode = s.get("review_mode", "interactive")
                meta_bits = [mode]
                total_commits = _to_int(s.get("total_commits", 0))
                if mode == "batch" and total_commits:
                    meta_bits.append(
                        f"commit {_to_int(s.get('current_commit_index', 0))}/{total_commits}"
                    )
                    if s.get("current_commit_sha"):
                        meta_bits.append(s["current_commit_sha"])
                max_turns = _to_int(s.get("max_turns", 0))
                if max_turns:
                    meta_bits.append(
                        f"turn {_to_int(s.get('current_turn', 0))}/{max_turns}"
                    )
                add(
                    f"[{sid}] Review ({', '.join(meta_bits)}) — {state_lbl}{buf_part}",
                    job_id=sid,
                )
                tc = s.get("tool_calls") or {}
                add(
                    f"    Tokens:   In {format_tokens(tot_u.get('input_tokens', 0))} | "
                    f"Out {format_tokens(tot_u.get('output_tokens', 0))} | "
                    f"Tools: {tc.get('total', 0)} | Elapsed: {elapsed}",
                    job_id=sid,
                )
            elif method == "code":
                preview = s.get("prompt_preview") or s.get("project_name") or ""
                preview_part = f" ({preview})" if preview else ""
                add(
                    f"[{sid}] Code{preview_part} — {state_lbl}{buf_part}",
                    job_id=sid,
                )
                ctx_files = _to_int(s.get("context_file_count", 0))
                ctx_bytes = _to_int(s.get("context_bytes", 0))
                add(
                    f"    Context:  {ctx_files} files ({format_bytes(ctx_bytes)}) | "
                    f"Tokens: In {format_tokens(tot_u.get('input_tokens', 0))} / "
                    f"Out {format_tokens(tot_u.get('output_tokens', 0))} | Elapsed: {elapsed}",
                    job_id=sid,
                )
            else:
                add(f"[{sid}] {method} — {state_lbl}{buf_part}", job_id=sid)

        for req in active_requests:
            rid = str(req.get("id", "?"))
            method = req.get("method", "request")
            started_at = _to_float(req.get("started_at"), default=now)
            elapsed = format_duration(max(0.0, now - started_at))
            r_model = req.get("model") or model
            add(f"[{rid}] {method} — running ({elapsed}) | {r_model}", job_id=rid)

        for job in legacy_jobs:
            jid = str(job.get("id", "?"))
            name = job.get("name", "Unknown")
            st = job.get("status", "Running...")
            add(f"[{jid}] {name} (local) — {st}", job_id=jid)

    # --- Recent Jobs ---
    if recent_jobs:
        add("")
        add(f"Recent Jobs (last {len(recent_jobs)})")
        add("-" * 77)
        for job in recent_jobs:
            jid = str(job.get("id", "?"))
            method = str(job.get("method", "job"))
            st = str(job.get("status", "ok"))
            dur = format_duration(job.get("duration"))
            age = format_age(job.get("finished_at"), now=now)
            u = job.get("usage")
            u_in = _to_int(u.get("input_tokens", 0)) if isinstance(u, dict) else 0
            u_out = _to_int(u.get("output_tokens", 0)) if isinstance(u, dict) else 0
            if isinstance(u, dict) and (u_in or u_out):
                est = (
                    _to_bool(u.get("estimated"))
                    or _to_int(u.get("estimated_calls", 0)) > 0
                )
                tok_str = (
                    f"In {format_tokens(u_in, estimated=est)} / "
                    f"Out {format_tokens(u_out, estimated=est)}"
                )
            elif job.get("detail"):
                tok_str = str(job["detail"])[:28]
            else:
                tok_str = "-"
            add(f"[{jid}] {method:<12} {st:<10} {dur:>7}   {tok_str:<24} ({age})")

    return lines, line_job_map


class StatusChannelHandler(BaseChannelHandler):
    """Handles responses for agent 'status' telemetry snapshots."""

    def handle_response(self, result):
        global _STATUS_IN_FLIGHT_SINCE, _LAST_AGENT_SNAPSHOT, _LAST_STATUS_ERROR
        self.finished = True
        _STATUS_IN_FLIGHT_SINCE = None
        _LAST_AGENT_SNAPSHOT = result
        _LAST_STATUS_ERROR = None
        render_status_buffer(result)

    def handle_error(self, error):
        global _STATUS_IN_FLIGHT_SINCE, _LAST_STATUS_ERROR
        self.finished = True
        _STATUS_IN_FLIGHT_SINCE = None
        err_msg = (
            error.get("message", "Unknown error")
            if isinstance(error, dict)
            else str(error)
        )
        _LAST_STATUS_ERROR = err_msg
        render_status_buffer(_LAST_AGENT_SNAPSHOT, error_msg=err_msg)


def _setup_status_highlights():
    util.setup_highlights()
    syntax_cmds = [
        "syntax clear",
        "syntax match ViminiPrompt /^Vimini Status.*/",
        "syntax match ViminiService /^=\\+$/",
        "syntax match ViminiService /^-\\+$/",
        "syntax match ViminiService /^\\(Active Chat Sessions\\|Active Jobs\\|Recent Jobs\\).*/",
        "syntax match ViminiAgentRequest /^\\[[^\\]]\\+\\]/",
        "syntax match ViminiThinking /^    \\(Context\\|Tokens\\|Tools\\):/",
        "syntax match ViminiError /^Warning:.*/",
        "syntax match ViminiError /\\<error\\>\\|\\<failed\\>/",
        "syntax match ViminiWaiting /waiting_approval\\|running_tool\\|streaming\\|thinking/",
    ]
    for cmd in syntax_cmds:
        try:
            vim.command(cmd)
        except Exception:
            pass


def _update_buffer_preserving_view(buf, lines):
    win_nr = -1
    try:
        win_nr = int(vim.eval(f"bufwinnr({buf.number})"))
    except Exception:
        win_nr = -1

    saved_view = None
    curr_win = None
    switched = False
    if win_nr > 0:
        try:
            curr_win = int(vim.eval("winnr()"))
            if curr_win != win_nr:
                vim.command(f"noautocmd {win_nr}wincmd w")
                switched = True
            saved_view = vim.eval("winsaveview()")
        except Exception:
            saved_view = None

    try:
        vim.command(f"call setbufvar({buf.number}, '&modifiable', 1)")
        try:
            buf[:] = lines
        finally:
            vim.command(f"call setbufvar({buf.number}, '&modifiable', 0)")

        if saved_view and isinstance(saved_view, dict) and lines:
            try:
                max_line = len(lines)
                restored_view = {}
                for k, v in saved_view.items():
                    try:
                        restored_view[k] = int(v)
                    except (ValueError, TypeError):
                        restored_view[k] = v
                if _to_int(restored_view.get("lnum", 1), default=1) > max_line:
                    restored_view["lnum"] = max_line
                if _to_int(restored_view.get("topline", 1), default=1) > max_line:
                    restored_view["topline"] = max(1, max_line)
                vim.command(
                    f"call winrestview(json_decode({json.dumps(json.dumps(restored_view))}))"
                )
            except Exception:
                pass
    finally:
        if switched and curr_win is not None:
            try:
                vim.command(f"noautocmd {curr_win}wincmd w")
            except Exception:
                pass


def render_status_buffer(agent_snapshot=None, error_msg=None):
    """Renders the Vimini Status buffer if it exists and is currently visible."""
    global _LINE_JOB_MAP
    buf = _find_status_buffer()
    if buf is None:
        try:
            vim.command("call ViminiInternalStopStatusTimer()")
        except Exception:
            pass
        return

    try:
        win_nr = int(vim.eval(f"bufwinnr({buf.number})"))
    except Exception:
        win_nr = -1

    if win_nr == -1:
        return

    client_state = _collect_client_state()
    lines, line_job_map = build_status_lines(
        agent_snapshot=agent_snapshot,
        client_state=client_state,
        error_msg=error_msg,
    )
    _LINE_JOB_MAP = line_job_map
    _update_buffer_preserving_view(buf, lines)


def request_status_update(force=False):
    """
    Timer/manual refresh entry point.
    Stops the timer when the status buffer is hidden/deleted, renders local state
    if the agent channel is closed, or sends a non-overlapping 'status' RPC.
    """
    global _STATUS_IN_FLIGHT_SINCE

    buf = _find_status_buffer()
    if buf is None:
        _STATUS_IN_FLIGHT_SINCE = None
        try:
            vim.command("call ViminiInternalStopStatusTimer()")
        except Exception:
            pass
        return

    try:
        win_nr = int(vim.eval(f"bufwinnr({buf.number})"))
    except Exception:
        win_nr = -1

    if win_nr == -1:
        _STATUS_IN_FLIGHT_SINCE = None
        try:
            vim.command("call ViminiInternalStopStatusTimer()")
        except Exception:
            pass
        return

    chan_status = get_channel_status()
    if chan_status != "open":
        _STATUS_IN_FLIGHT_SINCE = None
        render_status_buffer(None, error_msg=_LAST_STATUS_ERROR)
        return

    now = time.monotonic()
    if (
        not force
        and _STATUS_IN_FLIGHT_SINCE is not None
        and (now - _STATUS_IN_FLIGHT_SINCE) < _IN_FLIGHT_TIMEOUT_SECONDS
    ):
        return

    _STATUS_IN_FLIGHT_SINCE = now
    handler = StatusChannelHandler(STATUS_REQUEST_ID)
    register_handler(STATUS_REQUEST_ID, handler)
    req = {
        "jsonrpc": "2.0",
        "id": STATUS_REQUEST_ID,
        "method": "status",
        "params": {},
    }
    sent = util.send_channel_request(req, silent=True)
    if not sent:
        _STATUS_IN_FLIGHT_SINCE = None
        render_status_buffer(_LAST_AGENT_SNAPSHOT, error_msg="Failed to query agent.")


def jump_to_selected_job():
    """
    Jumps from a session/job line in the Vimini Status buffer to the matching
    Vim buffer (if one exists).
    """
    try:
        line_nr = int(vim.current.window.cursor[0])
    except Exception:
        return

    job_id = _LINE_JOB_MAP.get(line_nr)
    if not job_id:
        try:
            line_text = vim.current.line
            m = re.match(r"^\s*\[([^\]]+)\]", line_text)
            if m:
                job_id = m.group(1)
        except Exception:
            job_id = None

    if not job_id:
        util.display_message("No job selected on this line.")
        return

    target_buf = util.find_buffer_by_job_id(job_id)
    if target_buf is None:
        util.display_message(f"No open Vim buffer found for job [{job_id}].")
        return

    try:
        win_nr = int(vim.eval(f"bufwinnr({target_buf.number})"))
        if win_nr != -1:
            vim.command(f"{win_nr}wincmd w")
        else:
            util.new_split()
            vim.command(f"buffer {target_buf.number}")
    except Exception as e:
        util.display_message(f"Could not switch to buffer: {e}", error=True)


def show_status():
    """Opens or focuses the Vimini Status buffer and starts live telemetry refresh."""
    util.log_info("show_status()")
    buf = _find_status_buffer()

    if buf is not None:
        win_nr = int(vim.eval(f"bufwinnr({buf.number})"))
        if win_nr != -1:
            vim.command(f"{win_nr}wincmd w")
        else:
            util.new_split()
            vim.command(f"buffer {buf.number}")
    else:
        util.new_split()
        safe_name = STATUS_BUFFER_NAME.replace(" ", "\\ ")
        vim.command(f"file {safe_name}")
        vim.command("setlocal buftype=nofile")
        vim.command("setlocal bufhidden=hide")
        vim.command("setlocal noswapfile")
        vim.command("setlocal nowrap")
        vim.command("setlocal filetype=viministatus")
        _setup_status_highlights()
        vim.command(
            "nnoremap <buffer> <silent> r :call ViminiInternalUpdateStatus(0)<CR>"
        )
        vim.command("nnoremap <buffer> <silent> q :close<CR>")
        vim.command(
            "nnoremap <buffer> <silent> <CR> :call ViminiInternalStatusJump()<CR>"
        )
        vim.command(
            "autocmd BufWinEnter <buffer> call ViminiInternalStartStatusTimer() | call ViminiInternalUpdateStatus(0)"
        )
        vim.command(
            "autocmd BufWinLeave,BufHidden,BufWipeout <buffer> call ViminiInternalStopStatusTimer()"
        )

    render_status_buffer(_LAST_AGENT_SNAPSHOT, error_msg=_LAST_STATUS_ERROR)
    request_status_update(force=True)
    vim.command("call ViminiInternalStartStatusTimer()")
