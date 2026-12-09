import json
import logging
import urllib.request
import urllib.error
from typing import Any, Dict, Iterator, List, Optional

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
    DEFAULT_API_VERSION,
    load_backend_api_key,
    strip_api_version,
)

logger = logging.getLogger("vimini_agent")

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com"


def _parse_openai_usage(usage_dict: Any) -> Optional[TokenUsage]:
    if not isinstance(usage_dict, dict):
        return None
    input_tokens = safe_int(usage_dict.get("prompt_tokens"))
    output_tokens = safe_int(usage_dict.get("completion_tokens"))
    total_tokens = safe_int(usage_dict.get("total_tokens"))

    prompt_details = usage_dict.get("prompt_tokens_details")
    cache_read = (
        safe_int(prompt_details.get("cached_tokens"))
        if isinstance(prompt_details, dict)
        else 0
    )
    if cache_read == 0:
        cache_read = safe_int(usage_dict.get("prompt_cache_hit_tokens"))

    completion_details = usage_dict.get("completion_tokens_details")
    thought_tokens = (
        safe_int(completion_details.get("reasoning_tokens"))
        if isinstance(completion_details, dict)
        else 0
    )

    if total_tokens == 0:
        total_tokens = input_tokens + output_tokens

    usage = TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
        cache_read_tokens=cache_read,
        total_tokens=total_tokens,
    )
    return usage if usage.has_data() else None


def _parse_openai_responses_usage(usage_dict: Any) -> Optional[TokenUsage]:
    if not isinstance(usage_dict, dict):
        return None
    input_tokens = safe_int(usage_dict.get("input_tokens"))
    output_tokens = safe_int(usage_dict.get("output_tokens"))
    total_tokens = safe_int(usage_dict.get("total_tokens"))

    input_details = usage_dict.get("input_tokens_details")
    cache_read = (
        safe_int(input_details.get("cached_tokens"))
        if isinstance(input_details, dict)
        else 0
    )

    output_details = usage_dict.get("output_tokens_details")
    thought_tokens = (
        safe_int(output_details.get("reasoning_tokens"))
        if isinstance(output_details, dict)
        else 0
    )

    if total_tokens == 0:
        total_tokens = input_tokens + output_tokens

    usage = TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
        cache_read_tokens=cache_read,
        total_tokens=total_tokens,
    )
    return usage if usage.has_data() else None


def convert_schema_to_openai(schema: Any) -> Dict[str, Any]:
    """
    Converts a Google GenAI types.Schema or dict into OpenAI-compatible JSON schema.
    """
    if schema is None:
        return {"type": "object", "properties": {}}

    if isinstance(schema, dict):
        res = dict(schema)
        if "type" in res:
            res["type"] = str(res["type"]).lower().split(".")[-1]
        if "properties" in res and isinstance(res["properties"], dict):
            res["properties"] = {
                k: convert_schema_to_openai(v) for k, v in res["properties"].items()
            }
        if "items" in res and res["items"] is not None:
            res["items"] = convert_schema_to_openai(res["items"])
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
            k: convert_schema_to_openai(v) for k, v in properties.items()
        }

    required = getattr(schema, "required", None)
    if required and isinstance(required, list):
        res["required"] = required

    enum = getattr(schema, "enum", None)
    if enum and isinstance(enum, list):
        res["enum"] = enum

    items = getattr(schema, "items", None)
    if items is not None:
        res["items"] = convert_schema_to_openai(items)

    return res


def convert_tools_to_openai(tools: Any) -> List[Dict[str, Any]]:
    """
    Converts a list of GenAI Tool or FunctionDeclaration objects to OpenAI tools format.
    """
    if not tools:
        return []

    openai_tools: List[Dict[str, Any]] = []

    tool_items = tools if isinstance(tools, (list, tuple)) else [tools]

    for item in tool_items:
        if isinstance(item, dict):
            if item.get("type") == "function" and "function" in item:
                openai_tools.append(item)
            elif "name" in item:
                openai_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": item["name"],
                            "description": item.get("description", ""),
                            "parameters": convert_schema_to_openai(
                                item.get("parameters")
                            ),
                        },
                    }
                )
            continue

        # Handle google.genai.types.Tool
        if hasattr(item, "function_declarations") and item.function_declarations:
            for fd in item.function_declarations:
                openai_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": fd.name,
                            "description": getattr(fd, "description", "") or "",
                            "parameters": convert_schema_to_openai(
                                getattr(fd, "parameters", None)
                            ),
                        },
                    }
                )
            continue

        # Handle google.genai.types.FunctionDeclaration
        if hasattr(item, "name"):
            openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": item.name,
                        "description": getattr(item, "description", "") or "",
                        "parameters": convert_schema_to_openai(
                            getattr(item, "parameters", None)
                        ),
                    },
                }
            )

    return openai_tools


def _ensure_responses_object_properties(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return schema
    res = dict(schema)
    if res.get("type") == "object":
        res.setdefault("properties", {})
    if isinstance(res.get("properties"), dict):
        res["properties"] = {
            k: _ensure_responses_object_properties(v)
            for k, v in res["properties"].items()
        }
    if res.get("items") is not None:
        res["items"] = _ensure_responses_object_properties(res["items"])
    return res


def convert_tools_to_openai_responses(tools: Any) -> List[Dict[str, Any]]:
    """
    Converts tool declarations into OpenAI Responses API function tool format:
    [{"type": "function", "name": ..., "description": ..., "parameters": ..., "strict": False}].
    """
    if not tools:
        return []

    responses_tools: List[Dict[str, Any]] = []
    for item in convert_tools_to_openai(tools):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "function" and isinstance(item.get("function"), dict):
            fn = item["function"]
            params = fn.get("parameters")
            if isinstance(params, dict):
                params = _ensure_responses_object_properties(params)
            else:
                params = {"type": "object", "properties": {}}
            strict = fn.get("strict")
            if strict is None:
                strict = False
            responses_tools.append(
                {
                    "type": "function",
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "parameters": params,
                    "strict": bool(strict),
                }
            )
        elif item.get("type") == "function" and "name" in item:
            flat_tool = dict(item)
            params = flat_tool.get("parameters")
            if isinstance(params, dict):
                flat_tool["parameters"] = _ensure_responses_object_properties(params)
            if "strict" not in flat_tool or flat_tool["strict"] is None:
                flat_tool["strict"] = False
            responses_tools.append(flat_tool)
    return responses_tools


def _is_responses_unsupported_error(err: Exception) -> bool:
    """
    Returns True when an HTTP error on turn 1 indicates the upstream endpoint
    does not support the stateful OpenAI Responses API.
    """
    err_str = str(err)
    return any(f"HTTP error {code}" in err_str for code in (400, 404, 405, 422, 501))


def _is_expired_response_id_error(err: Exception) -> bool:
    """
    Returns True when an HTTP error on a chained Responses API turn indicates
    that previous_response_id is expired, unknown, or no longer stored.
    """
    err_str = str(err)
    if "HTTP error 400" not in err_str and "HTTP error 404" not in err_str:
        return False
    lower = err_str.lower()
    return any(
        token in lower
        for token in ("previous_response_id", "not found", "expired", "does not exist")
    )


class ProxyChatSession(BaseChatSession):
    def __init__(
        self,
        backend: "ProxyBackend",
        model: str,
        system_instruction: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        responses_tools: Optional[List[Dict[str, Any]]] = None,
    ):
        self.backend = backend
        self.model = model
        self.system_instruction = system_instruction
        self.tools = tools or []
        self.responses_tools = (
            responses_tools
            if responses_tools is not None
            else convert_tools_to_openai_responses(self.tools)
        )
        self.messages: List[Dict[str, Any]] = []
        if system_instruction:
            self.messages.append({"role": "system", "content": system_instruction})
        self._use_responses_api: bool = bool(
            backend.use_stateful_api and backend._supports_responses_api
        )
        self._last_response_id: Optional[str] = None
        self._session_mode: str = (
            "stateful (responses)" if self._use_responses_api else "stateless"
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
        message_count = 0
        for msg in self.messages:
            role = str(msg.get("role") or "unknown")
            if role == "system":
                continue
            message_count += 1
            role_counts[role] = role_counts.get(role, 0) + 1
            approx_chars += measure_payload_chars(msg.get("content"))
            if "tool_calls" in msg:
                approx_chars += measure_payload_chars(msg.get("tool_calls"))
        return {
            "message_count": message_count,
            "approx_chars": approx_chars,
            "role_counts": role_counts,
        }

    @staticmethod
    def _merge_streamed_function_name(current: str, incoming: str) -> str:
        """
        Merge streamed function name deltas without duplicating repeated names.

        Most providers stream function names as either one complete value or as
        chunks. Some OpenAI-compatible providers repeat the complete function
        name in subsequent deltas. Preserve chunked names while avoiding
        corruption such as "read_fileread_file".
        """
        if not incoming:
            return current or ""
        if not current or incoming == current:
            return incoming
        if incoming.startswith(current):
            return incoming
        return current + incoming

    @staticmethod
    def _merge_streamed_tool_call(
        target: Dict[str, Any], source: Dict[str, Any]
    ) -> None:
        """
        Merge a streamed OpenAI-compatible tool_call delta.

        Some providers expose OpenAI-compatible APIs while still requiring
        opaque provider metadata to be replayed verbatim on the assistant
        tool-call message in the next request. Google Gemini is one such
        provider: when thinking/tool calls are used, it may attach a
        thought_signature to function-call parts, and later rejects the
        conversation if that signature is dropped.

        Keep this strictly inside the ProxyAPI backend: the public Vimini
        abstraction still exposes only ToolCall(name, args, call_id), while the
        backend preserves unknown protocol fields in its own message history.
        """
        if source.get("id"):
            target["id"] = source.get("id")
        if source.get("type"):
            target["type"] = source.get("type")

        source_function = source.get("function") or {}
        target_function = target.setdefault("function", {})
        if source_function.get("name"):
            target_function["name"] = ProxyChatSession._merge_streamed_function_name(
                target_function.get("name", ""), source_function.get("name", "")
            )
        if source_function.get("arguments"):
            target_function["arguments"] = target_function.get(
                "arguments", ""
            ) + source_function.get("arguments", "")

        # Preserve provider-specific function metadata, for example Gemini's
        # opaque thought_signature, without exposing it through ToolCall.
        for key, value in source_function.items():
            if key in ("name", "arguments"):
                continue
            if value is not None:
                target_function[key] = value

        # Preserve provider-specific top-level metadata as well.
        for key, value in source.items():
            if key in ("index", "id", "type", "function"):
                continue
            if value is not None:
                target[key] = value

    def _append_input_to_shadow_history(
        self, prompt_or_tool_responses: Any
    ) -> List[Dict[str, Any]]:
        """
        Appends incoming user prompts or tool responses to the local shadow
        message list (Chat Completions format) and returns the corresponding
        Responses API delta input items for this turn.
        """
        delta_items: List[Dict[str, Any]] = []
        if isinstance(prompt_or_tool_responses, str):
            self.messages.append({"role": "user", "content": prompt_or_tool_responses})
            delta_items.append({"role": "user", "content": prompt_or_tool_responses})
        elif isinstance(prompt_or_tool_responses, ToolResponse):
            content = (
                prompt_or_tool_responses.response
                if isinstance(prompt_or_tool_responses.response, str)
                else json.dumps(prompt_or_tool_responses.response)
            )
            call_id = prompt_or_tool_responses.call_id or "call_0"
            self.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": prompt_or_tool_responses.name,
                    "content": content,
                }
            )
            delta_items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": content,
                }
            )
        elif isinstance(prompt_or_tool_responses, list):
            for i, item in enumerate(prompt_or_tool_responses):
                if isinstance(item, ToolResponse):
                    content = (
                        item.response
                        if isinstance(item.response, str)
                        else json.dumps(item.response)
                    )
                    call_id = item.call_id or f"call_{i}"
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "name": item.name,
                            "content": content,
                        }
                    )
                    delta_items.append(
                        {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": content,
                        }
                    )
                elif isinstance(item, dict):
                    self.messages.append(item)
                    if item.get("role") == "tool" and "tool_call_id" in item:
                        delta_items.append(
                            {
                                "type": "function_call_output",
                                "call_id": item["tool_call_id"],
                                "output": str(item.get("content", "")),
                            }
                        )
                    else:
                        delta_items.append(dict(item))
        elif isinstance(prompt_or_tool_responses, dict):
            self.messages.append(prompt_or_tool_responses)
            delta_items.append(dict(prompt_or_tool_responses))
        return delta_items

    def _send_responses_stream(
        self, delta_input: List[Dict[str, Any]]
    ) -> Iterator[StreamChunk]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "input": delta_input,
            "store": True,
            "stream": True,
        }
        if self.system_instruction:
            payload["instructions"] = self.system_instruction
        if self.responses_tools:
            payload["tools"] = self.responses_tools
        if self._last_response_id:
            payload["previous_response_id"] = self._last_response_id

        logger.info(
            f"ProxyChatSession: POST /responses (model={self.model}, "
            f"chained={bool(self._last_response_id)})"
        )
        resp = self.backend._make_request("/responses", data=payload, stream=True)

        accumulated_text = ""
        accumulated_thought = ""
        saw_responses_event = False
        candidate_response_id: Optional[str] = None
        completed_response_id: Optional[str] = None
        final_usage: Optional[TokenUsage] = None
        function_calls: Dict[int, Dict[str, Any]] = {}
        item_id_to_index: Dict[str, int] = {}
        call_id_to_index: Dict[str, int] = {}

        def _get_or_create_fn_entry(
            out_idx: Optional[int],
            item_id: Optional[str],
            call_id: Optional[str] = None,
        ) -> Dict[str, Any]:
            resolved_idx: Optional[int] = None
            if item_id and item_id in item_id_to_index:
                resolved_idx = item_id_to_index[item_id]
            elif call_id and call_id in call_id_to_index:
                resolved_idx = call_id_to_index[call_id]
            elif isinstance(out_idx, int) and not isinstance(out_idx, bool):
                resolved_idx = out_idx
            if resolved_idx is None:
                resolved_idx = max(function_calls.keys()) + 1 if function_calls else 0
            if resolved_idx not in function_calls:
                function_calls[resolved_idx] = {
                    "item_id": item_id,
                    "call_id": None,
                    "name": "",
                    "arguments": "",
                    "args_dict": None,
                }
            entry = function_calls[resolved_idx]
            if item_id:
                item_id_to_index[item_id] = resolved_idx
                entry["item_id"] = item_id
            if call_id:
                call_id_to_index[call_id] = resolved_idx
                entry["call_id"] = call_id
            return entry

        def _set_fn_arguments(
            entry: Dict[str, Any],
            raw_args: Any,
            is_delta: bool = False,
            is_final: bool = False,
        ) -> None:
            if isinstance(raw_args, dict):
                if raw_args:
                    if is_final or entry["args_dict"] is None:
                        entry["args_dict"] = dict(raw_args)
                    else:
                        entry["args_dict"].update(raw_args)
                return
            if not isinstance(raw_args, str) or not raw_args:
                return
            if is_delta:
                current = entry.get("arguments", "")
                if current.strip() == "{}" and raw_args.lstrip().startswith("{"):
                    entry["arguments"] = raw_args
                else:
                    entry["arguments"] = current + raw_args
            else:
                if raw_args.strip() and (
                    raw_args.strip() != "{}"
                    or not (entry.get("arguments") or "").strip()
                ):
                    entry["arguments"] = raw_args

        sse_stream = self.backend._read_sse_stream(resp)
        try:
            for event_data in sse_stream:
                if not isinstance(event_data, dict):
                    continue
                event_type = event_data.get("type", "")
                if event_type.startswith("response."):
                    saw_responses_event = True

                if event_type == "response.created":
                    resp_obj = event_data.get("response")
                    if isinstance(resp_obj, dict) and resp_obj.get("id"):
                        candidate_response_id = str(resp_obj["id"])

                elif event_type == "response.output_text.delta":
                    text_chunk = event_data.get("delta") or ""
                    if text_chunk:
                        accumulated_text += text_chunk
                        yield StreamChunk(text=text_chunk)

                elif event_type in (
                    "response.reasoning_summary_text.delta",
                    "response.reasoning_text.delta",
                ):
                    thought_chunk = event_data.get("delta") or ""
                    if thought_chunk:
                        accumulated_thought += thought_chunk
                        yield StreamChunk(thought=thought_chunk)

                elif event_type == "response.output_item.added":
                    item = event_data.get("item")
                    if isinstance(item, dict) and item.get("type") == "function_call":
                        out_idx = event_data.get("output_index")
                        item_id = item.get("id")
                        call_id = item.get("call_id")
                        entry = _get_or_create_fn_entry(out_idx, item_id, call_id)
                        if not entry.get("call_id") and item_id:
                            entry["call_id"] = item_id
                        if item.get("name"):
                            entry["name"] = self._merge_streamed_function_name(
                                entry.get("name", ""), item["name"]
                            )
                        _set_fn_arguments(
                            entry, item.get("arguments"), is_delta=False, is_final=False
                        )

                elif event_type == "response.function_call_arguments.delta":
                    entry = _get_or_create_fn_entry(
                        event_data.get("output_index"),
                        event_data.get("item_id"),
                        event_data.get("call_id"),
                    )
                    _set_fn_arguments(
                        entry, event_data.get("delta"), is_delta=True, is_final=False
                    )

                elif event_type == "response.function_call_arguments.done":
                    entry = _get_or_create_fn_entry(
                        event_data.get("output_index"),
                        event_data.get("item_id"),
                        event_data.get("call_id"),
                    )
                    _set_fn_arguments(
                        entry,
                        event_data.get("arguments"),
                        is_delta=False,
                        is_final=True,
                    )
                    if event_data.get("name"):
                        entry["name"] = event_data["name"]

                elif event_type == "response.output_item.done":
                    item = event_data.get("item")
                    if isinstance(item, dict):
                        if item.get("type") == "function_call":
                            out_idx = event_data.get("output_index")
                            item_id = item.get("id")
                            call_id = item.get("call_id")
                            entry = _get_or_create_fn_entry(out_idx, item_id, call_id)
                            if not entry.get("call_id") and item_id:
                                entry["call_id"] = item_id
                            if item.get("name"):
                                entry["name"] = item["name"]
                            _set_fn_arguments(
                                entry,
                                item.get("arguments"),
                                is_delta=False,
                                is_final=True,
                            )
                        elif item.get("type") == "message" and not accumulated_text:
                            content_parts = item.get("content") or []
                            fallback_text = "".join(
                                p.get("text", "")
                                for p in content_parts
                                if isinstance(p, dict)
                                and p.get("type") in ("output_text", "text")
                            )
                            if fallback_text:
                                accumulated_text += fallback_text
                                yield StreamChunk(text=fallback_text)

                elif event_type == "response.completed":
                    resp_obj = event_data.get("response")
                    if isinstance(resp_obj, dict):
                        if resp_obj.get("id"):
                            completed_response_id = str(resp_obj["id"])
                        elif candidate_response_id:
                            completed_response_id = candidate_response_id
                        parsed_usage = _parse_openai_responses_usage(
                            resp_obj.get("usage")
                        )
                        if parsed_usage is not None:
                            final_usage = parsed_usage
                        if isinstance(resp_obj.get("output"), list):
                            had_function_calls = bool(function_calls)
                            for idx, out_item in enumerate(resp_obj["output"]):
                                if not isinstance(out_item, dict):
                                    continue
                                if out_item.get("type") == "function_call":
                                    item_id = out_item.get("id")
                                    call_id = out_item.get("call_id")
                                    if not had_function_calls:
                                        entry = _get_or_create_fn_entry(
                                            idx, item_id, call_id
                                        )
                                        if not entry.get("call_id") and item_id:
                                            entry["call_id"] = item_id
                                        entry["name"] = out_item.get("name", "")
                                        _set_fn_arguments(
                                            entry,
                                            out_item.get("arguments"),
                                            is_delta=False,
                                            is_final=True,
                                        )
                                    else:
                                        matched_idx: Optional[int] = None
                                        if item_id and item_id in item_id_to_index:
                                            matched_idx = item_id_to_index[item_id]
                                        elif call_id and call_id in call_id_to_index:
                                            matched_idx = call_id_to_index[call_id]
                                        elif idx in function_calls:
                                            matched_idx = idx
                                        if matched_idx is not None:
                                            entry = function_calls[matched_idx]
                                            if call_id:
                                                entry["call_id"] = call_id
                                                call_id_to_index[call_id] = matched_idx
                                            if out_item.get("name") and not entry.get(
                                                "name"
                                            ):
                                                entry["name"] = out_item["name"]
                                            _set_fn_arguments(
                                                entry,
                                                out_item.get("arguments"),
                                                is_delta=False,
                                                is_final=True,
                                            )
                                elif (
                                    out_item.get("type") == "message"
                                    and not accumulated_text
                                ):
                                    content_parts = out_item.get("content") or []
                                    fallback_text = "".join(
                                        p.get("text", "")
                                        for p in content_parts
                                        if isinstance(p, dict)
                                        and p.get("type") in ("output_text", "text")
                                    )
                                    if fallback_text:
                                        accumulated_text += fallback_text
                                        yield StreamChunk(text=fallback_text)
                    elif candidate_response_id:
                        completed_response_id = candidate_response_id
                    # OpenAI Responses SSE does not emit [DONE]; stop reading
                    # immediately so keep-alive connections never block on EOF.
                    break

                elif event_type == "response.incomplete":
                    resp_obj = event_data.get("response")
                    if isinstance(resp_obj, dict):
                        parsed_usage = _parse_openai_responses_usage(
                            resp_obj.get("usage")
                        )
                        if parsed_usage is not None:
                            final_usage = parsed_usage
                    break

                elif event_type in ("response.failed", "error"):
                    err_obj = event_data.get("error")
                    if err_obj is None and isinstance(event_data.get("response"), dict):
                        err_obj = event_data["response"].get("error")
                    if isinstance(err_obj, dict):
                        err_msg = err_obj.get("message") or str(err_obj)
                    else:
                        err_msg = str(
                            err_obj or event_data.get("message") or "Unknown error"
                        )
                    raise RuntimeError(f"ProxyAPI Responses error: {err_msg}")
        finally:
            sse_stream.close()

        if not saw_responses_event and not accumulated_text and not function_calls:
            raise RuntimeError(
                "ProxyAPI HTTP error 400: /responses returned no Responses API events"
            )

        if completed_response_id:
            self._last_response_id = completed_response_id
            self._session_mode = "stateful (responses)"

        completed_tool_calls: List[ToolCall] = []
        if function_calls:
            for idx in sorted(function_calls.keys()):
                fn_info = function_calls[idx]
                fn_name = (fn_info.get("name") or "").strip()
                if not fn_name:
                    continue
                call_id = fn_info.get("call_id") or f"call_{idx}"
                if isinstance(fn_info.get("args_dict"), dict) and fn_info["args_dict"]:
                    args_dict = dict(fn_info["args_dict"])
                else:
                    args_str = fn_info.get("arguments", "")
                    if args_str.strip():
                        try:
                            parsed = json.loads(args_str)
                            args_dict = (
                                parsed
                                if isinstance(parsed, dict)
                                else {"input": parsed}
                            )
                        except Exception:
                            args_dict = {"raw": args_str}
                    else:
                        args_dict = {}
                completed_tool_calls.append(
                    ToolCall(
                        name=fn_name,
                        args=args_dict,
                        call_id=call_id,
                    )
                )
        tc_summary = [(tc.name, sorted(tc.args.keys())) for tc in completed_tool_calls]
        logger.info(
            f"ProxyChatSession: /responses finished (id={completed_response_id}, "
            f"tool_calls={len(completed_tool_calls)}, calls={tc_summary})"
        )
        if completed_tool_calls:
            yield StreamChunk(tool_calls=completed_tool_calls, usage=final_usage)
        elif final_usage is not None:
            yield StreamChunk(usage=final_usage)

        # Mirror assistant turn into local shadow history for stats & fallback
        asst_msg: Dict[str, Any] = {"role": "assistant"}
        if accumulated_text:
            asst_msg["content"] = accumulated_text
        if completed_tool_calls:
            asst_msg["tool_calls"] = [
                {
                    "id": tc.call_id or f"call_{i}",
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.args)},
                }
                for i, tc in enumerate(completed_tool_calls)
            ]
        if accumulated_text or completed_tool_calls:
            self.messages.append(asst_msg)

    def _send_chat_completions_stream(self) -> Iterator[StreamChunk]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": list(self.messages),
            "stream": True,
        }
        if self.tools:
            payload["tools"] = self.tools

        logger.info(
            f"ProxyChatSession: POST /chat/completions (model={self.model}, "
            f"messages={len(self.messages)})"
        )
        resp = self.backend._make_stream_request("/chat/completions", payload)

        accumulated_text = ""
        accumulated_thought = ""
        tool_call_chunks: Dict[int, Dict[str, Any]] = {}
        final_usage: Optional[TokenUsage] = None

        for event_data in self.backend._read_sse_stream(resp):
            parsed_usage = _parse_openai_usage(event_data.get("usage"))
            if parsed_usage is not None:
                final_usage = parsed_usage

            choices = event_data.get("choices", [])
            if not choices:
                continue

            delta = choices[0].get("delta", {})
            text_chunk = delta.get("content") or ""
            thought_chunk = (
                delta.get("reasoning_content") or delta.get("reasoning") or ""
            )

            if text_chunk:
                accumulated_text += text_chunk
            if thought_chunk:
                accumulated_thought += thought_chunk

            raw_tool_calls = delta.get("tool_calls")
            if raw_tool_calls:
                for tc in raw_tool_calls:
                    idx = tc.get("index", 0)
                    if idx not in tool_call_chunks:
                        tool_call_chunks[idx] = {
                            "id": tc.get("id"),
                            "type": tc.get("type") or "function",
                            "function": {"name": "", "arguments": ""},
                        }
                    self._merge_streamed_tool_call(tool_call_chunks[idx], tc)

            if text_chunk or thought_chunk:
                yield StreamChunk(text=text_chunk, thought=thought_chunk)

        # Assemble completed tool calls
        completed_tool_calls: List[ToolCall] = []
        if tool_call_chunks:
            for idx in sorted(tool_call_chunks.keys()):
                tc_info = tool_call_chunks[idx]
                call_id = tc_info.get("id") or f"call_{idx}"
                fn_info = tc_info.get("function", {})
                args_str = fn_info.get("arguments", "")
                try:
                    args_dict = json.loads(args_str) if args_str else {}
                except Exception:
                    args_dict = {"raw": args_str}

                completed_tool_calls.append(
                    ToolCall(
                        name=fn_info.get("name", ""),
                        args=args_dict,
                        call_id=call_id,
                    )
                )

            yield StreamChunk(tool_calls=completed_tool_calls, usage=final_usage)
        elif final_usage is not None:
            yield StreamChunk(usage=final_usage)

        # Record assistant response in local conversation history
        asst_msg: Dict[str, Any] = {"role": "assistant"}
        if accumulated_text:
            asst_msg["content"] = accumulated_text
        if completed_tool_calls:
            asst_msg["tool_calls"] = []
            for idx, tc in zip(sorted(tool_call_chunks.keys()), completed_tool_calls):
                raw_tool_call = dict(tool_call_chunks.get(idx, {}))
                raw_function = dict(raw_tool_call.get("function", {}))
                raw_function["name"] = tc.name
                raw_function["arguments"] = json.dumps(tc.args)

                raw_tool_call["id"] = tc.call_id or f"call_{idx}"
                raw_tool_call["type"] = raw_tool_call.get("type") or "function"
                raw_tool_call["function"] = raw_function
                asst_msg["tool_calls"].append(raw_tool_call)
        if accumulated_text or completed_tool_calls:
            self.messages.append(asst_msg)

    def send_message_stream(
        self, prompt_or_tool_responses: Any
    ) -> Iterator[StreamChunk]:
        delta_input = self._append_input_to_shadow_history(prompt_or_tool_responses)

        if (
            self._use_responses_api
            and self._last_response_id is None
            and not self.backend._supports_responses_api
        ):
            self._use_responses_api = False
            self._session_mode = "stateless"

        if self._use_responses_api:
            chunks_yielded = False
            try:
                for chunk in self._send_responses_stream(delta_input):
                    chunks_yielded = True
                    yield chunk
                return
            except RuntimeError as e:
                if not chunks_yielded:
                    if (
                        self._last_response_id is None
                        and _is_responses_unsupported_error(e)
                    ):
                        logger.info(
                            "ProxyAPI endpoint does not support /responses; "
                            "falling back to stateless /chat/completions."
                        )
                        self.backend._supports_responses_api = False
                        self._use_responses_api = False
                        self._session_mode = "stateless"
                        yield from self._send_chat_completions_stream()
                        return
                    if (
                        self._last_response_id is not None
                        and _is_expired_response_id_error(e)
                    ):
                        logger.warning(
                            "ProxyAPI previous_response_id rejected or expired; "
                            "falling back to stateless /chat/completions with shadow history."
                        )
                        self._use_responses_api = False
                        self._last_response_id = None
                        self._session_mode = "stateless"
                        yield from self._send_chat_completions_stream()
                        return
                raise

        yield from self._send_chat_completions_stream()


class ProxyBackend(BaseClient):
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
        self._supports_stream_usage = True
        self.use_stateful_api: bool = resolve_use_stateful_api(
            explicit=use_stateful_api, backend_config=self.config
        )
        self._supports_responses_api: bool = self.use_stateful_api

        self.api_version = (
            str(self.config.get("api_version") or DEFAULT_API_VERSION)
            .strip()
            .strip("/")
        )

        url = base_url or self.config.get("base_url") or DEFAULT_OPENAI_BASE_URL
        # The API version is owned by the backend, not the configuration, so
        # strip it if a legacy versioned base_url is supplied.
        self.base_url = strip_api_version(url, api_version=self.api_version)
        self.headers = dict(headers or self.config.get("headers", {}))

    @property
    def api_base_url(self) -> str:
        """
        Returns the versioned base URL used for API requests.
        """
        if not self.api_version:
            return self.base_url
        return f"{self.base_url}/{self.api_version}"

    def _make_request(
        self, endpoint: str, data: Optional[Dict[str, Any]] = None, stream: bool = False
    ):
        url = f"{self.api_base_url}{endpoint}"
        req_headers = {
            "Content-Type": "application/json",
            "User-Agent": "Vimini/ProxyAPI",
        }
        if self.api_key:
            req_headers["Authorization"] = f"Bearer {self.api_key}"
        req_headers.update(self.headers)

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
            logger.error(f"ProxyAPI HTTP error {e.code} for {url}: {err_body}")
            raise RuntimeError(f"ProxyAPI HTTP error {e.code}: {err_body}") from e
        except Exception as e:
            logger.error(f"ProxyAPI request error for {url}: {e}")
            raise RuntimeError(f"ProxyAPI connection error: {e}") from e

    def _make_stream_request(self, endpoint: str, payload: Dict[str, Any]):
        """
        Issues a streaming request with stream_options.include_usage=True when
        supported, falling back automatically if an upstream proxy rejects it.
        """
        if self._supports_stream_usage:
            req_payload = dict(payload)
            req_payload["stream_options"] = {"include_usage": True}
            try:
                return self._make_request(endpoint, data=req_payload, stream=True)
            except RuntimeError as e:
                err_str = str(e)
                if "HTTP error 400" in err_str or "HTTP error 422" in err_str:
                    logger.info(
                        "ProxyAPI rejected stream_options.include_usage; retrying without it."
                    )
                    self._supports_stream_usage = False
                    return self._make_request(endpoint, data=payload, stream=True)
                raise
        return self._make_request(endpoint, data=payload, stream=True)

    def _read_sse_stream(self, resp) -> Iterator[Dict[str, Any]]:
        buffer = ""
        done_sentinel = object()

        def parse_event(event_text: str):
            event_name = None
            data_lines = []
            for raw_event_line in event_text.splitlines():
                event_line = raw_event_line.rstrip("\r")
                if not event_line or event_line.startswith(":"):
                    continue
                if event_line.startswith("event:"):
                    event_name = event_line[6:].strip() or None
                elif event_line.startswith("data:"):
                    data_lines.append(event_line[5:].lstrip())

            if not data_lines:
                return None

            data_str = "\n".join(data_lines)
            if data_str == "[DONE]":
                return done_sentinel
            try:
                parsed = json.loads(data_str)
                if event_name and isinstance(parsed, dict) and "type" not in parsed:
                    parsed["type"] = event_name
                return parsed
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
                    if event is done_sentinel:
                        return
                    if event is not None:
                        yield event
                buffer = normalized

            if buffer.strip():
                event = parse_event(buffer)
                if event is done_sentinel:
                    return
                if event is not None:
                    yield event
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def list_models(self) -> List[Dict[str, Any]]:
        data = self._make_request("/models", stream=False)
        raw_models = data if isinstance(data, list) else data.get("data", [])
        models: List[Dict[str, Any]] = []
        for m in raw_models:
            if isinstance(m, str):
                m_id = m
                disp_name = m
                desc = ""
            elif isinstance(m, dict):
                m_id = m.get("id") or m.get("name")
                disp_name = m.get("name") or m_id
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
        messages: List[Dict[str, Any]] = []
        if isinstance(prompt, list):
            prompt_str = "\n\n".join(str(p) for p in prompt if p)
        elif isinstance(prompt, str):
            prompt_str = prompt
        else:
            prompt_str = str(prompt)
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt_str})

        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        self._last_usage = None
        data = self._make_request("/chat/completions", data=payload, stream=False)
        if isinstance(data, dict):
            self._last_usage = _parse_openai_usage(data.get("usage"))
        choices = data.get("choices", [])
        if choices:
            msg = choices[0].get("message", {})
            return msg.get("content", "") or ""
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
        messages: List[Dict[str, Any]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})

        if isinstance(prompt, list):
            prompt_str = "\n\n".join(str(p) for p in prompt if p)
        elif isinstance(prompt, str):
            prompt_str = prompt
        else:
            prompt_str = str(prompt)
        messages.append({"role": "user", "content": prompt_str})

        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        if response_schema is not None:
            payload["response_format"] = {"type": "json_object"}
        resp = self._make_stream_request("/chat/completions", payload)
        final_usage: Optional[TokenUsage] = None
        for event_data in self._read_sse_stream(resp):
            parsed_usage = _parse_openai_usage(event_data.get("usage"))
            if parsed_usage is not None:
                final_usage = parsed_usage
            choices = event_data.get("choices", [])
            if not choices:
                continue
            delta = choices[0].get("delta", {})
            text_chunk = delta.get("content") or ""
            thought_chunk = (
                delta.get("reasoning_content") or delta.get("reasoning") or ""
            )
            if text_chunk or thought_chunk:
                yield StreamChunk(text=text_chunk, thought=thought_chunk)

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
        openai_tools = convert_tools_to_openai(tools)
        responses_tools = convert_tools_to_openai_responses(tools)
        return ProxyChatSession(
            backend=self,
            model=model,
            system_instruction=system_instruction,
            tools=openai_tools,
            responses_tools=responses_tools,
        )
