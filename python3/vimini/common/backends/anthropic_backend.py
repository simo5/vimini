import json
import logging
import urllib.parse
import urllib.request
import urllib.error
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from vimini.common.backends.base import (
    BaseChatSession,
    BaseClient,
    StreamChunk,
    TokenUsage,
    ToolCall,
    ToolResponse,
    measure_payload_chars,
    resolve_use_stateful_api,
    safe_int,
)
from vimini.common.config import (
    DEFAULT_ANTHROPIC_MAX_TOKENS,
    DEFAULT_API_VERSION,
    MIN_ANTHROPIC_THINKING_BUDGET_TOKENS,
    load_backend_api_key,
    parse_positive_int,
    strip_api_version,
)

logger = logging.getLogger("vimini_agent")

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_MESSAGE_THREADS_BETA = "message-threads-2026-08-12"

_THREAD_REPLAY_ERROR_CODES = (
    "thread_not_found",
    "thread_already_continued",
    "thread_continue_in_flight",
    "thread_fingerprint_mismatch",
)
_THREAD_ORG_UNSUPPORTED_FLAGS = ("hipaa", "inference_hooks")


def _extract_anthropic_error_info(
    err: Exception,
) -> Tuple[Optional[int], Optional[str], List[str], str]:
    """
    Parses HTTP status code, Anthropic structured error_code, unsupported
    feature list, and lowercased body text from an Anthropic RuntimeError.
    """
    err_str = str(err)
    status_code: Optional[int] = None
    body = err_str
    prefix = "Anthropic HTTP error "
    if prefix in err_str:
        after = err_str.split(prefix, 1)[1]
        code_part, _, rest = after.partition(":")
        code_part = code_part.strip()
        if code_part.isdigit():
            status_code = int(code_part)
        body = rest.strip()

    error_code: Optional[str] = None
    unsupported: List[str] = []
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict):
                details = err_obj.get("details")
                if isinstance(details, dict):
                    raw_code = details.get("error_code")
                    if isinstance(raw_code, str) and raw_code:
                        error_code = raw_code
                    raw_unsup = details.get("unsupported")
                    if isinstance(raw_unsup, list):
                        unsupported = [str(x) for x in raw_unsup if x]
    except Exception:
        pass

    return status_code, error_code, unsupported, body.lower()


def _is_thread_not_found_error(err: Exception) -> bool:
    status_code, error_code, _, body_lower = _extract_anthropic_error_info(err)
    if error_code == "thread_not_found":
        return True
    return status_code == 404 and "thread_not_found" in body_lower


def _is_thread_replay_error(err: Exception) -> bool:
    """
    Returns True when a Message Threads continue request failed because the
    server could not continue the thread and the client should replay the full
    conversation in a fresh create request.
    """
    status_code, error_code, _, body_lower = _extract_anthropic_error_info(err)
    if error_code in _THREAD_REPLAY_ERROR_CODES:
        return True
    if status_code == 404 and "thread_not_found" in body_lower:
        return True
    if status_code == 400 and any(
        code in body_lower for code in _THREAD_REPLAY_ERROR_CODES
    ):
        return True
    return False


def _is_thread_unsupported_error(err: Exception) -> bool:
    """
    Returns True when the server explicitly rejects Message Threads with
    thread_unsupported_request.
    """
    status_code, error_code, _, body_lower = _extract_anthropic_error_info(err)
    if error_code == "thread_unsupported_request":
        return True
    return status_code in (400, 422, 405, 501) and (
        "thread_unsupported_request" in body_lower
    )


def _is_thread_create_fallback_error(err: Exception) -> bool:
    """
    Returns True when a turn-1 (or replay) threaded create request failed with
    an HTTP status that may indicate the endpoint, proxy, or organization does
    not support Message Threads.
    """
    status_code, error_code, _, body_lower = _extract_anthropic_error_info(err)
    if error_code == "thread_unsupported_request":
        return True
    if status_code in (400, 422, 405, 501):
        return True
    if status_code == 404 and any(
        tok in body_lower for tok in ("thread", "message-threads", "anthropic-beta")
    ):
        return True
    return False


def _is_thread_org_or_endpoint_unsupported_error(err: Exception) -> bool:
    """
    Returns True when an unsupported-thread error reflects an organization-wide
    or endpoint-wide incompatibility (so threading should be disabled for the
    backend instance) rather than a single-request feature conflict.
    """
    status_code, error_code, unsupported, _ = _extract_anthropic_error_info(err)
    if error_code == "thread_unsupported_request":
        if not unsupported:
            return True
        return any(flag in _THREAD_ORG_UNSUPPORTED_FLAGS for flag in unsupported)
    return status_code in (400, 404, 422, 405, 501)


def _merge_request_headers(
    req_headers: Dict[str, str], extra_headers: Optional[Dict[str, str]]
) -> None:
    """
    Merges extra_headers into req_headers in place, combining comma-separated
    anthropic-beta values case-insensitively without duplicates.
    """
    if not extra_headers:
        return
    for key, value in extra_headers.items():
        if key.lower() == "anthropic-beta":
            existing_key = next(
                (k for k in req_headers if k.lower() == "anthropic-beta"),
                None,
            )
            existing_vals = (
                [
                    v.strip()
                    for v in str(req_headers[existing_key]).split(",")
                    if v.strip()
                ]
                if existing_key is not None
                else []
            )
            new_vals = [v.strip() for v in str(value).split(",") if v.strip()]
            merged = list(existing_vals)
            for v in new_vals:
                if v not in merged:
                    merged.append(v)
            req_headers[existing_key or key] = ",".join(merged)
        else:
            req_headers[key] = value


def _parse_anthropic_usage(usage_dict: Any) -> Optional[TokenUsage]:
    if not isinstance(usage_dict, dict):
        return None
    uncached_input = safe_int(usage_dict.get("input_tokens"))
    cache_read = safe_int(usage_dict.get("cache_read_input_tokens"))
    cache_creation = safe_int(usage_dict.get("cache_creation_input_tokens"))
    input_tokens = uncached_input + cache_read + cache_creation
    output_tokens = safe_int(usage_dict.get("output_tokens"))
    total_tokens = input_tokens + output_tokens
    usage = TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        total_tokens=total_tokens,
    )
    return usage if usage.has_data() else None


def _merge_anthropic_usage_fields(target: Dict[str, int], raw: Any) -> None:
    if not isinstance(raw, dict):
        return
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ):
        if key in raw:
            val = safe_int(raw.get(key))
            if val > 0 or key not in target:
                target[key] = val


def convert_schema_to_anthropic(schema: Any) -> Dict[str, Any]:
    """
    Converts a Google GenAI types.Schema, Vimini Schema, or dict into
    an Anthropic-compatible JSON schema.
    """
    if schema is None:
        return {"type": "object", "properties": {}}

    if isinstance(schema, dict):
        res = dict(schema)
        if "type" in res:
            res["type"] = str(res["type"]).lower().split(".")[-1]
        if "properties" in res and isinstance(res["properties"], dict):
            res["properties"] = {
                k: convert_schema_to_anthropic(v) for k, v in res["properties"].items()
            }
        if "items" in res and res["items"] is not None:
            res["items"] = convert_schema_to_anthropic(res["items"])
        res.setdefault("type", "object")
        if res.get("type") == "object":
            res.setdefault("properties", {})
        return res

    type_val = getattr(schema, "type", "object")
    type_str = str(type_val).lower().split(".")[-1]
    if type_str == "type":
        type_str = "object"

    res: Dict[str, Any] = {"type": type_str}

    desc = getattr(schema, "description", None)
    if desc:
        res["description"] = desc

    properties = getattr(schema, "properties", None)
    if properties and isinstance(properties, dict):
        res["properties"] = {
            k: convert_schema_to_anthropic(v) for k, v in properties.items()
        }

    required = getattr(schema, "required", None)
    if required and isinstance(required, list):
        res["required"] = required

    enum = getattr(schema, "enum", None)
    if enum and isinstance(enum, list):
        res["enum"] = enum

    items = getattr(schema, "items", None)
    if items is not None:
        res["items"] = convert_schema_to_anthropic(items)

    if res.get("type") == "object":
        res.setdefault("properties", {})

    return res


def convert_tools_to_anthropic(tools: Any) -> List[Dict[str, Any]]:
    """
    Converts a list of GenAI Tool, FunctionDeclaration, or dict objects
    to Anthropic tools format.
    """
    if not tools:
        return []

    anthropic_tools: List[Dict[str, Any]] = []
    tool_items = tools if isinstance(tools, (list, tuple)) else [tools]

    for item in tool_items:
        if isinstance(item, dict):
            if "name" in item and "input_schema" in item:
                anthropic_tools.append(item)
            elif item.get("type") == "function" and "function" in item:
                fn = item["function"]
                anthropic_tools.append(
                    {
                        "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "input_schema": convert_schema_to_anthropic(
                            fn.get("parameters")
                        ),
                    }
                )
            elif "name" in item:
                anthropic_tools.append(
                    {
                        "name": item["name"],
                        "description": item.get("description", ""),
                        "input_schema": convert_schema_to_anthropic(
                            item.get("parameters") or item.get("input_schema")
                        ),
                    }
                )
            continue

        # Handle google.genai.types.Tool or vimini.common.backends.base.Tool
        if hasattr(item, "function_declarations") and item.function_declarations:
            for fd in item.function_declarations:
                anthropic_tools.append(
                    {
                        "name": fd.name,
                        "description": getattr(fd, "description", "") or "",
                        "input_schema": convert_schema_to_anthropic(
                            getattr(fd, "parameters", None)
                        ),
                    }
                )
            continue

        # Handle FunctionDeclaration
        if hasattr(item, "name"):
            anthropic_tools.append(
                {
                    "name": item.name,
                    "description": getattr(item, "description", "") or "",
                    "input_schema": convert_schema_to_anthropic(
                        getattr(item, "parameters", None)
                    ),
                }
            )

    return anthropic_tools


class AnthropicChatSession(BaseChatSession):
    def __init__(
        self,
        backend: "AnthropicBackend",
        model: str,
        system_instruction: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ):
        self.backend = backend
        self.model = model
        self.system_instruction = system_instruction
        self.tools = tools or []
        self.messages: List[Dict[str, Any]] = []
        self._use_message_threads: bool = bool(
            backend.use_stateful_api and backend._supports_message_threads
        )
        self._last_message_id: Optional[str] = None
        self._threaded_message_count: int = 0
        self._replayed_on_previous_turn: bool = False
        self._session_mode: str = (
            "stateful (threads)" if self._use_message_threads else "stateless"
        )

    def has_history(self) -> bool:
        return False

    def get_history(self) -> List[Any]:
        return []

    def get_session_mode(self) -> str:
        return self._session_mode

    def get_history_stats(self) -> Dict[str, Any]:
        role_counts: Dict[str, int] = {}
        approx_chars = 0
        for msg in self.messages:
            role = str(msg.get("role") or "unknown")
            role_counts[role] = role_counts.get(role, 0) + 1
            approx_chars += measure_payload_chars(msg.get("content"))
        return {
            "message_count": len(self.messages),
            "approx_chars": approx_chars,
            "role_counts": role_counts,
        }

    def _disable_session_threading(self, disable_backend: bool = False) -> None:
        if disable_backend:
            self.backend._supports_message_threads = False
        self._use_message_threads = False
        self._last_message_id = None
        self._threaded_message_count = 0
        self._replayed_on_previous_turn = False
        self._session_mode = "stateless"

    def _get_pending_tool_use_ids(self) -> List[str]:
        """
        Returns any tool_use IDs from the most recent assistant turn that do
        not yet have a corresponding tool_result in the following user turn.
        """
        if not self.messages:
            return []

        last_msg = self.messages[-1]
        if last_msg.get("role") == "assistant":
            asst_content = last_msg.get("content")
            if not isinstance(asst_content, list):
                return []
            return [
                block["id"]
                for block in asst_content
                if isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id")
            ]

        if (
            len(self.messages) >= 2
            and last_msg.get("role") == "user"
            and self.messages[-2].get("role") == "assistant"
        ):
            asst_content = self.messages[-2].get("content")
            if not isinstance(asst_content, list):
                return []
            tool_use_ids = [
                block["id"]
                for block in asst_content
                if isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id")
            ]
            if not tool_use_ids:
                return []

            user_content = last_msg.get("content")
            answered_ids: Set[str] = set()
            if isinstance(user_content, list):
                answered_ids = {
                    block["tool_use_id"]
                    for block in user_content
                    if isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and block.get("tool_use_id")
                }
            return [tid for tid in tool_use_ids if tid not in answered_ids]

        return []

    def _resolve_tool_use_id(
        self,
        call_id: Optional[str],
        index: int = 0,
        used_ids: Optional[Set[str]] = None,
    ) -> str:
        """
        Resolves the tool_use_id for a ToolResponse. Prefers an explicit
        call_id, then falls back to the next unanswered tool_use ID in
        conversation history, and finally to a deterministic 'toolu_{index}'.
        """
        if call_id:
            if used_ids is not None:
                used_ids.add(call_id)
            return call_id

        for pending_id in self._get_pending_tool_use_ids():
            if used_ids is None or pending_id not in used_ids:
                if used_ids is not None:
                    used_ids.add(pending_id)
                return pending_id

        fallback_id = f"toolu_{index}"
        if used_ids is not None:
            used_ids.add(fallback_id)
        return fallback_id

    @staticmethod
    def _make_unexecuted_tool_result(tool_use_id: str) -> Dict[str, Any]:
        return {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": "Tool call not executed.",
            "is_error": True,
        }

    def _synthesize_pending_tool_results(
        self, exclude_ids: Optional[Set[str]] = None
    ) -> None:
        """
        Synthesizes error tool_result blocks for any unanswered tool_use IDs
        so that Anthropic's strict tool_use -> tool_result pairing invariant
        is preserved even if a turn was cancelled or only partially answered.
        """
        pending_ids = [
            tid
            for tid in self._get_pending_tool_use_ids()
            if not exclude_ids or tid not in exclude_ids
        ]
        if not pending_ids:
            return

        synthesized = [self._make_unexecuted_tool_result(tid) for tid in pending_ids]

        if self.messages and self.messages[-1].get("role") == "user":
            prev = self.messages[-1]["content"]
            if isinstance(prev, list):
                # Keep all tool_result blocks at the start of the user content list.
                tool_results = [
                    b
                    for b in prev
                    if isinstance(b, dict) and b.get("type") == "tool_result"
                ]
                other_blocks = [
                    b
                    for b in prev
                    if not (isinstance(b, dict) and b.get("type") == "tool_result")
                ]
                self.messages[-1]["content"] = tool_results + synthesized + other_blocks
            elif isinstance(prev, str):
                self.messages[-1]["content"] = synthesized + [
                    {"type": "text", "text": prev}
                ]
        else:
            self.messages.append({"role": "user", "content": synthesized})

    def _append_user_content(self, content: Any) -> None:
        """
        Appends user content while strictly preserving Anthropic's rules that
        messages must alternate between 'user' and 'assistant' and that every
        assistant tool_use block must be immediately answered by a tool_result.
        """
        if isinstance(content, str):
            self._synthesize_pending_tool_results()
        elif isinstance(content, list):
            provided_ids = {
                item.get("tool_use_id")
                for item in content
                if isinstance(item, dict)
                and item.get("type") == "tool_result"
                and item.get("tool_use_id")
            }
            has_non_tool_result = any(
                not (isinstance(item, dict) and item.get("type") == "tool_result")
                for item in content
            )
            if has_non_tool_result:
                self._synthesize_pending_tool_results(exclude_ids=provided_ids)

        if self.messages and self.messages[-1].get("role") == "user":
            prev = self.messages[-1]["content"]
            if isinstance(prev, str) and isinstance(content, str):
                self.messages[-1]["content"] = f"{prev}\n\n{content}"
            elif isinstance(prev, list) and isinstance(content, list):
                self.messages[-1]["content"] = prev + content
            elif isinstance(prev, list) and isinstance(content, str):
                self.messages[-1]["content"] = prev + [
                    {"type": "text", "text": content}
                ]
            elif isinstance(prev, str) and isinstance(content, list):
                self.messages[-1]["content"] = [
                    {"type": "text", "text": prev}
                ] + content
        else:
            self.messages.append({"role": "user", "content": content})

    def _append_role_message(self, msg: Dict[str, Any]) -> None:
        role = msg.get("role")
        content = msg.get("content", "")
        if role == "user":
            self._append_user_content(content)
            return

        self._synthesize_pending_tool_results()
        self.messages.append({"role": role, "content": content})

    def _append_input(self, prompt_or_tool_responses: Any) -> None:
        if isinstance(prompt_or_tool_responses, str):
            self._append_user_content(prompt_or_tool_responses)
        elif isinstance(prompt_or_tool_responses, ToolResponse):
            content = (
                prompt_or_tool_responses.response
                if isinstance(prompt_or_tool_responses.response, str)
                else json.dumps(prompt_or_tool_responses.response)
            )
            tool_use_id = self._resolve_tool_use_id(
                prompt_or_tool_responses.call_id, index=0
            )
            self._append_user_content(
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": content,
                    }
                ]
            )
        elif isinstance(prompt_or_tool_responses, list):
            tool_results = []
            text_items = []
            used_ids: Set[str] = {
                item.call_id
                for item in prompt_or_tool_responses
                if isinstance(item, ToolResponse) and item.call_id
            }

            def flush_pending_user_items() -> None:
                nonlocal tool_results, text_items
                if tool_results:
                    self._append_user_content(tool_results)
                    tool_results = []
                if text_items:
                    self._append_user_content("\n\n".join(text_items))
                    text_items = []

            for i, item in enumerate(prompt_or_tool_responses):
                if isinstance(item, ToolResponse):
                    content = (
                        item.response
                        if isinstance(item.response, str)
                        else json.dumps(item.response)
                    )
                    tool_use_id = self._resolve_tool_use_id(
                        item.call_id, index=i, used_ids=used_ids
                    )
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": content,
                        }
                    )
                elif isinstance(item, dict):
                    if item.get("type") == "tool_result":
                        resolved_item = dict(item)
                        if not resolved_item.get("tool_use_id"):
                            resolved_item["tool_use_id"] = self._resolve_tool_use_id(
                                None, index=i, used_ids=used_ids
                            )
                        else:
                            used_ids.add(resolved_item["tool_use_id"])
                        tool_results.append(resolved_item)
                    elif "tool_call_id" in item:
                        tool_use_id = self._resolve_tool_use_id(
                            item.get("tool_call_id"), index=i, used_ids=used_ids
                        )
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_use_id,
                                "content": str(item.get("content", "")),
                            }
                        )
                    elif "role" in item:
                        flush_pending_user_items()
                        self._append_role_message(item)
                    else:
                        tool_results.append(item)
                else:
                    text_items.append(str(item))

            flush_pending_user_items()
        elif isinstance(prompt_or_tool_responses, dict):
            if "role" in prompt_or_tool_responses:
                self._append_role_message(prompt_or_tool_responses)
            else:
                self._append_user_content(json.dumps(prompt_or_tool_responses))

        # Ensure any remaining unanswered tool_use blocks are closed out
        # before sending the request.
        self._synthesize_pending_tool_results()

    def _build_messages_payload(
        self,
        messages: List[Dict[str, Any]],
        thread_mode: Optional[str],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.backend.max_tokens,
            "messages": messages,
            "stream": True,
        }
        # Message Threads treat system and tools as create-only fields;
        # sending either on a continue request returns a 400 error.
        if thread_mode != "continue":
            if self.system_instruction:
                payload["system"] = self.system_instruction
            if self.tools:
                payload["tools"] = self.tools
        if self.backend.thinking_budget_tokens:
            payload["thinking"] = {
                "type": "enabled",
                "budget_tokens": self.backend.thinking_budget_tokens,
            }
        if thread_mode == "create":
            payload["thread"] = {"type": "create"}
        elif thread_mode == "continue":
            payload["thread"] = {
                "type": "continue",
                "previous_message_id": self._last_message_id,
            }
        return payload

    def _open_messages_stream(
        self,
        messages: List[Dict[str, Any]],
        thread_mode: Optional[str],
    ):
        payload = self._build_messages_payload(messages, thread_mode=thread_mode)
        logger.info(
            f"AnthropicChatSession: POST /messages (model={self.model}, "
            f"thread={thread_mode or 'stateless'}, messages={len(messages)})"
        )
        if thread_mode is not None:
            return self.backend._make_request(
                "/messages",
                data=payload,
                stream=True,
                extra_headers={"anthropic-beta": ANTHROPIC_MESSAGE_THREADS_BETA},
            )
        return self.backend._make_request("/messages", data=payload, stream=True)

    def _consume_messages_stream(
        self,
        resp,
        thread_mode: Optional[str],
    ) -> Iterator[StreamChunk]:
        accumulated_text = ""
        accumulated_thought = ""
        content_blocks: Dict[int, Dict[str, Any]] = {}
        raw_usage: Dict[str, int] = {}
        candidate_message_id: Optional[str] = None
        stop_reason: Optional[str] = None
        used_fallback_model = False
        saw_message_stop = False

        for event_data in self.backend._read_sse_stream(resp):
            event_type = event_data.get("type")

            if event_type == "message_start":
                msg_obj = event_data.get("message")
                if isinstance(msg_obj, dict):
                    if msg_obj.get("id"):
                        candidate_message_id = str(msg_obj["id"])
                    _merge_anthropic_usage_fields(raw_usage, msg_obj.get("usage"))

            elif event_type == "message_delta":
                delta_obj = event_data.get("delta")
                if isinstance(delta_obj, dict) and delta_obj.get("stop_reason"):
                    stop_reason = str(delta_obj["stop_reason"])
                usage_obj = event_data.get("usage")
                if isinstance(usage_obj, dict):
                    iterations = usage_obj.get("iterations")
                    if isinstance(iterations, list):
                        for item in iterations:
                            if (
                                isinstance(item, dict)
                                and item.get("type") == "fallback_message"
                            ):
                                used_fallback_model = True
                _merge_anthropic_usage_fields(raw_usage, usage_obj)

            elif event_type == "content_block_start":
                idx = event_data.get("index", 0)
                content_blocks[idx] = dict(event_data.get("content_block", {}))
                if content_blocks[idx].get("type") == "tool_use":
                    content_blocks[idx]["partial_json"] = ""

            elif event_type == "content_block_delta":
                idx = event_data.get("index", 0)
                delta = event_data.get("delta", {})
                delta_type = delta.get("type")
                text_chunk = ""
                thought_chunk = ""

                if delta_type == "text_delta":
                    text_chunk = delta.get("text", "") or ""
                    accumulated_text += text_chunk
                    if idx not in content_blocks:
                        content_blocks[idx] = {"type": "text", "text": ""}
                    content_blocks[idx]["text"] = (
                        content_blocks[idx].get("text", "") + text_chunk
                    )
                elif delta_type == "thinking_delta":
                    thought_chunk = delta.get("thinking", "") or ""
                    accumulated_thought += thought_chunk
                    if idx not in content_blocks:
                        content_blocks[idx] = {"type": "thinking", "thinking": ""}
                    content_blocks[idx]["thinking"] = (
                        content_blocks[idx].get("thinking", "") + thought_chunk
                    )
                elif delta_type == "signature_delta":
                    sig = delta.get("signature", "") or ""
                    if idx not in content_blocks:
                        content_blocks[idx] = {"type": "thinking", "thinking": ""}
                    content_blocks[idx]["signature"] = (
                        content_blocks[idx].get("signature", "") + sig
                    )
                elif delta_type == "input_json_delta":
                    partial = delta.get("partial_json", "") or ""
                    if idx not in content_blocks:
                        content_blocks[idx] = {"type": "tool_use", "partial_json": ""}
                    content_blocks[idx]["partial_json"] = (
                        content_blocks[idx].get("partial_json", "") + partial
                    )

                if text_chunk or thought_chunk:
                    yield StreamChunk(text=text_chunk, thought=thought_chunk)

            elif event_type == "content_block_stop":
                pass

            elif event_type == "message_stop":
                saw_message_stop = True

        final_usage = _parse_anthropic_usage(raw_usage) if raw_usage else None

        # Assemble completed tool calls
        completed_tool_calls: List[ToolCall] = []
        for idx in sorted(content_blocks.keys()):
            block = content_blocks[idx]
            if block.get("type") == "tool_use":
                call_id = block.get("id") or f"toolu_{idx}"
                name = block.get("name", "")
                partial_json = block.get("partial_json", "")
                if partial_json:
                    try:
                        args = json.loads(partial_json)
                    except Exception:
                        args = {"raw": partial_json}
                else:
                    args = block.get("input") or {}
                if not isinstance(args, dict):
                    args = {"input": args}
                completed_tool_calls.append(
                    ToolCall(name=name, args=args, call_id=call_id)
                )

        if completed_tool_calls:
            yield StreamChunk(tool_calls=completed_tool_calls, usage=final_usage)
        elif final_usage is not None:
            yield StreamChunk(usage=final_usage)

        # Record assistant response in local conversation history
        asst_content = []
        for idx in sorted(content_blocks.keys()):
            block = content_blocks[idx]
            b_type = block.get("type")
            if b_type == "text":
                txt = block.get("text", "")
                if txt:
                    asst_content.append({"type": "text", "text": txt})
            elif b_type == "thinking":
                # Anthropic rejects assistant thinking blocks lacking a non-empty
                # signature or non-empty thinking text.
                thk = block.get("thinking", "")
                sig = block.get("signature", "")
                if thk and sig:
                    asst_content.append(
                        {"type": "thinking", "thinking": thk, "signature": sig}
                    )
            elif b_type == "redacted_thinking":
                # Anthropic requires redacted_thinking blocks to be echoed back verbatim.
                data = block.get("data", "")
                if data:
                    asst_content.append({"type": "redacted_thinking", "data": data})
            elif b_type == "tool_use":
                call_id = block.get("id") or f"toolu_{idx}"
                name = block.get("name", "")
                partial_json = block.get("partial_json", "")
                if partial_json:
                    try:
                        args = json.loads(partial_json)
                    except Exception:
                        args = {"raw": partial_json}
                else:
                    args = block.get("input") or {}
                asst_content.append(
                    {
                        "type": "tool_use",
                        "id": call_id,
                        "name": name,
                        "input": args,
                    }
                )

        appended_assistant = False
        if asst_content:
            self.messages.append({"role": "assistant", "content": asst_content})
            appended_assistant = True
        elif accumulated_text:
            self.messages.append({"role": "assistant", "content": accumulated_text})
            appended_assistant = True

        # Advance server thread cursor only when the stream completed cleanly
        # with message_stop and produced a chainable assistant response.
        if thread_mode is not None:
            if (
                saw_message_stop
                and candidate_message_id
                and appended_assistant
                and stop_reason != "refusal"
                and not used_fallback_model
            ):
                self._last_message_id = candidate_message_id
                self._threaded_message_count = len(self.messages)
                self._session_mode = "stateful (threads)"
                if thread_mode == "continue":
                    self._replayed_on_previous_turn = False
            else:
                self._last_message_id = None
                self._threaded_message_count = 0

    def send_message_stream(
        self, prompt_or_tool_responses: Any
    ) -> Iterator[StreamChunk]:
        pre_len = len(self.messages)
        prev_last_role = self.messages[-1].get("role") if self.messages else None

        self._append_input(prompt_or_tool_responses)

        if (
            self._use_message_threads
            and self._last_message_id is None
            and not self.backend._supports_message_threads
        ):
            self._disable_session_threading(disable_backend=False)

        if not self._use_message_threads:
            resp = self._open_messages_stream(list(self.messages), thread_mode=None)
            yield from self._consume_messages_stream(resp, thread_mode=None)
            return

        can_continue = (
            self._last_message_id is not None
            and pre_len == self._threaded_message_count
            and prev_last_role == "assistant"
            and len(self.messages) > pre_len
        )

        if can_continue:
            delta_messages = list(self.messages[pre_len:])
            try:
                resp = self._open_messages_stream(
                    delta_messages, thread_mode="continue"
                )
            except RuntimeError as e:
                if _is_thread_replay_error(e):
                    if (
                        _is_thread_not_found_error(e)
                        and self._replayed_on_previous_turn
                    ):
                        logger.warning(
                            "Anthropic Message Threads returned thread_not_found "
                            "immediately after replay; continuing session statelessly."
                        )
                        resp = self._open_messages_stream(
                            list(self.messages), thread_mode=None
                        )
                        self._disable_session_threading(disable_backend=False)
                        yield from self._consume_messages_stream(resp, thread_mode=None)
                        return

                    logger.info(
                        "Anthropic Message Thread could not be continued; "
                        "replaying shadow history in a new thread."
                    )
                    self._last_message_id = None
                    self._threaded_message_count = 0
                    try:
                        resp = self._open_messages_stream(
                            list(self.messages), thread_mode="create"
                        )
                    except RuntimeError as create_err:
                        if _is_thread_create_fallback_error(create_err):
                            resp = self._open_messages_stream(
                                list(self.messages), thread_mode=None
                            )
                            self._disable_session_threading(
                                disable_backend=_is_thread_org_or_endpoint_unsupported_error(
                                    create_err
                                )
                            )
                            yield from self._consume_messages_stream(
                                resp, thread_mode=None
                            )
                            return
                        raise
                    self._replayed_on_previous_turn = True
                    yield from self._consume_messages_stream(resp, thread_mode="create")
                    return

                if _is_thread_unsupported_error(e):
                    logger.info(
                        "Anthropic Message Threads unsupported for request; "
                        "falling back to stateless /messages."
                    )
                    resp = self._open_messages_stream(
                        list(self.messages), thread_mode=None
                    )
                    self._disable_session_threading(
                        disable_backend=_is_thread_org_or_endpoint_unsupported_error(e)
                    )
                    yield from self._consume_messages_stream(resp, thread_mode=None)
                    return

                raise

            yield from self._consume_messages_stream(resp, thread_mode="continue")
            return

        # Turn 1 (or fresh thread after refusal / non-chainable prior turn)
        try:
            resp = self._open_messages_stream(list(self.messages), thread_mode="create")
        except RuntimeError as e:
            if _is_thread_create_fallback_error(e):
                logger.info(
                    "Anthropic endpoint rejected Message Threads create; "
                    "retrying stateless /messages."
                )
                resp = self._open_messages_stream(list(self.messages), thread_mode=None)
                self._disable_session_threading(
                    disable_backend=_is_thread_org_or_endpoint_unsupported_error(e)
                )
                yield from self._consume_messages_stream(resp, thread_mode=None)
                return
            raise

        yield from self._consume_messages_stream(resp, thread_mode="create")


class AnthropicBackend(BaseClient):
    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        use_stateful_api: Optional[bool] = None,
    ):
        self.config = config or {}
        if api_key is None and config:
            api_key = load_backend_api_key(config)
        self.api_key = api_key
        self._last_usage: Optional[TokenUsage] = None
        self.use_stateful_api: bool = resolve_use_stateful_api(
            explicit=use_stateful_api, backend_config=self.config
        )
        self._supports_message_threads: bool = self.use_stateful_api

        self.api_version = (
            str(self.config.get("api_version") or DEFAULT_API_VERSION)
            .strip()
            .strip("/")
        )

        url = base_url or self.config.get("base_url") or DEFAULT_ANTHROPIC_BASE_URL
        # The API version is owned by the backend, not the configuration, so
        # strip it if a legacy versioned base_url is supplied.
        self.base_url = strip_api_version(url, api_version=self.api_version)

        self.headers = dict(headers or self.config.get("headers", {}))
        self.anthropic_version = self.config.get("anthropic_version") or "2023-06-01"

        raw_max_tokens = self.config.get("max_tokens")
        if raw_max_tokens is None or raw_max_tokens == "":
            self.max_tokens = DEFAULT_ANTHROPIC_MAX_TOKENS
        else:
            self.max_tokens = parse_positive_int(raw_max_tokens, "max_tokens")

        raw_thinking_budget = self.config.get("thinking_budget_tokens")
        if raw_thinking_budget is None or raw_thinking_budget == "":
            self.thinking_budget_tokens: Optional[int] = None
        else:
            budget = parse_positive_int(raw_thinking_budget, "thinking_budget_tokens")
            if budget < MIN_ANTHROPIC_THINKING_BUDGET_TOKENS:
                raise ValueError(
                    f"Invalid 'thinking_budget_tokens' ({budget}): must be at least {MIN_ANTHROPIC_THINKING_BUDGET_TOKENS}"
                )
            if budget >= self.max_tokens:
                raise ValueError(
                    f"Invalid 'thinking_budget_tokens' ({budget}): must be less than 'max_tokens' ({self.max_tokens})"
                )
            self.thinking_budget_tokens = budget

    @property
    def api_base_url(self) -> str:
        """
        Returns the versioned base URL used for API requests.
        """
        if not self.api_version:
            return self.base_url
        return f"{self.base_url}/{self.api_version}"

    def _make_request(
        self,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        extra_headers: Optional[Dict[str, str]] = None,
    ):
        url = f"{self.api_base_url}{endpoint}"
        req_headers = {
            "Content-Type": "application/json",
            "anthropic-version": self.anthropic_version,
            "User-Agent": "Vimini/AnthropicAPI",
        }
        if self.api_key:
            req_headers["x-api-key"] = self.api_key
        req_headers.update(self.headers)
        _merge_request_headers(req_headers, extra_headers)

        body_bytes = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers=req_headers,
            method="POST" if data is not None else "GET",
        )

        try:
            resp = urllib.request.urlopen(req, timeout=120 if stream else 60)
            if stream:
                return resp
            resp_bytes = resp.read()
            return json.loads(resp_bytes.decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            logger.error(f"Anthropic HTTP error {e.code} for {url}: {err_body}")
            raise RuntimeError(f"Anthropic HTTP error {e.code}: {err_body}") from e
        except Exception as e:
            logger.error(f"Anthropic request error for {url}: {e}")
            raise RuntimeError(f"Anthropic connection error: {e}") from e

    def _read_sse_stream(self, resp) -> Iterator[Dict[str, Any]]:
        buffer = ""

        def parse_event(event_text: str):
            data_lines = []
            for raw_event_line in event_text.splitlines():
                event_line = raw_event_line.rstrip("\r")
                if not event_line or event_line.startswith(":"):
                    continue
                if event_line.startswith("data:"):
                    data_lines.append(event_line[5:].lstrip())

            if not data_lines:
                return None

            data_str = "\n".join(data_lines)
            try:
                return json.loads(data_str)
            except json.JSONDecodeError:
                return None

        try:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace")
                buffer += line
                normalized = buffer.replace("\r\n", "\n").replace("\r", "\n")
                while "\n\n" in normalized:
                    event_text, normalized = normalized.split("\n\n", 1)
                    event = parse_event(event_text)
                    if event is not None:
                        if event.get("type") == "error":
                            err = event.get("error", {})
                            msg = err.get("message") or str(err)
                            raise RuntimeError(f"Anthropic streaming error: {msg}")
                        yield event
                        if event.get("type") == "message_stop":
                            return
                buffer = normalized

            if buffer.strip():
                event = parse_event(buffer)
                if event is not None:
                    if event.get("type") == "error":
                        err = event.get("error", {})
                        msg = err.get("message") or str(err)
                        raise RuntimeError(f"Anthropic streaming error: {msg}")
                    yield event
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def list_models(self) -> List[Dict[str, Any]]:
        models: List[Dict[str, Any]] = []
        after_id: Optional[str] = None
        seen_cursors: Set[str] = set()

        while True:
            endpoint = "/models?limit=1000"
            if after_id:
                endpoint += f"&after_id={urllib.parse.quote(str(after_id))}"
            data = self._make_request(endpoint, stream=False)
            raw_models = data if isinstance(data, list) else data.get("data", [])
            for m in raw_models:
                if isinstance(m, str):
                    m_id = m
                    disp_name = m
                    desc = ""
                elif isinstance(m, dict):
                    m_id = m.get("id") or m.get("name")
                    disp_name = m.get("display_name") or m.get("name") or m_id
                    desc = m.get("description", "")
                else:
                    continue

                if not m_id:
                    continue

                models.append(
                    {
                        "name": m_id,
                        "display_name": disp_name,
                        "description": desc,
                        "supported_actions": ["generateContent"],
                    }
                )

            if not isinstance(data, dict) or not data.get("has_more"):
                break
            last_id = data.get("last_id")
            if not last_id or last_id in seen_cursors or not raw_models:
                break
            seen_cursors.add(last_id)
            after_id = last_id

        return models

    def generate_content(
        self,
        prompt: Any,
        model: str,
        system_instruction: Optional[str] = None,
        verbose: bool = False,
        response_schema: Optional[Any] = None,
        config: Optional[Any] = None,
    ) -> str:
        if isinstance(prompt, list):
            prompt_str = "\n\n".join(str(p) for p in prompt if p)
        elif isinstance(prompt, str):
            prompt_str = prompt
        else:
            prompt_str = str(prompt)

        payload: Dict[str, Any] = {
            "model": model,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": prompt_str}],
            "stream": False,
        }
        if system_instruction:
            payload["system"] = system_instruction
        if self.thinking_budget_tokens:
            payload["thinking"] = {
                "type": "enabled",
                "budget_tokens": self.thinking_budget_tokens,
            }

        self._last_usage = None
        data = self._make_request("/messages", data=payload, stream=False)
        if isinstance(data, dict):
            self._last_usage = _parse_anthropic_usage(data.get("usage"))
        content = data.get("content", [])
        if isinstance(content, list):
            text_parts = [
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            return "".join(text_parts)
        elif isinstance(content, str):
            return content
        return ""

    def generate_content_stream(
        self,
        prompt: Any,
        model: str,
        system_instruction: Optional[str] = None,
        verbose: bool = False,
        response_schema: Optional[Any] = None,
        config: Optional[Any] = None,
    ) -> Iterator[StreamChunk]:
        if isinstance(prompt, list):
            prompt_str = "\n\n".join(str(p) for p in prompt if p)
        elif isinstance(prompt, str):
            prompt_str = prompt
        else:
            prompt_str = str(prompt)

        payload: Dict[str, Any] = {
            "model": model,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": prompt_str}],
            "stream": True,
        }
        if system_instruction:
            payload["system"] = system_instruction
        if self.thinking_budget_tokens:
            payload["thinking"] = {
                "type": "enabled",
                "budget_tokens": self.thinking_budget_tokens,
            }

        resp = self._make_request("/messages", data=payload, stream=True)
        raw_usage: Dict[str, int] = {}
        for event_data in self._read_sse_stream(resp):
            event_type = event_data.get("type")
            if event_type == "message_start":
                msg_obj = event_data.get("message")
                if isinstance(msg_obj, dict):
                    _merge_anthropic_usage_fields(raw_usage, msg_obj.get("usage"))
            elif event_type == "message_delta":
                _merge_anthropic_usage_fields(raw_usage, event_data.get("usage"))
            elif event_type == "content_block_delta":
                delta = event_data.get("delta", {})
                delta_type = delta.get("type")
                text_chunk = ""
                thought_chunk = ""
                if delta_type == "text_delta":
                    text_chunk = delta.get("text", "") or ""
                elif delta_type == "thinking_delta":
                    thought_chunk = delta.get("thinking", "") or ""
                if text_chunk or thought_chunk:
                    yield StreamChunk(text=text_chunk, thought=thought_chunk)

        final_usage = _parse_anthropic_usage(raw_usage) if raw_usage else None
        if final_usage is not None:
            yield StreamChunk(usage=final_usage)

    def create_chat(
        self,
        model: str,
        system_instruction: Optional[str] = None,
        tools: Optional[Any] = None,
        history: Optional[Any] = None,
        verbose: bool = False,
        config: Optional[Any] = None,
    ) -> BaseChatSession:
        anthropic_tools = convert_tools_to_anthropic(tools)
        return AnthropicChatSession(
            backend=self,
            model=model,
            system_instruction=system_instruction,
            tools=anthropic_tools,
        )
