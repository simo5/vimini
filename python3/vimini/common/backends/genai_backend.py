import json
import re
import logging
from typing import Any, Dict, Iterator, List, Optional
from google.genai import types
from vimini.common.backends.base import (
    BaseChatSession,
    BaseClient,
    FunctionDeclaration,
    Schema,
    StreamChunk,
    TokenUsage,
    Tool,
    ToolCall,
    ToolResponse,
    measure_payload_chars,
    resolve_use_stateful_api,
    safe_int,
)
from vimini.common.genai import (
    get_client,
    load_api_key,
    create_generation_config,
)

logger = logging.getLogger("vimini_agent")


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _client_supports_interactions(client: Any) -> bool:
    """
    Detects at runtime whether the underlying google-genai client exposes
    the stateful Interactions API (`client.interactions.create`).
    """
    if client is None:
        return False
    if type(client).__module__.startswith("unittest.mock"):
        children = getattr(client, "_mock_children", {})
        if "interactions" not in children and "interactions" not in getattr(
            client, "__dict__", {}
        ):
            return False
    interactions = getattr(client, "interactions", None)
    if interactions is None:
        return False
    return callable(getattr(interactions, "create", None))


def _extract_genai_usage(obj: Any) -> Optional[TokenUsage]:
    meta = getattr(obj, "usage_metadata", None)
    if meta is None:
        return None
    input_tokens = safe_int(getattr(meta, "prompt_token_count", 0))
    output_tokens = safe_int(getattr(meta, "candidates_token_count", 0))
    thought_tokens = safe_int(getattr(meta, "thoughts_token_count", 0))
    cache_read_tokens = safe_int(getattr(meta, "cached_content_token_count", 0))
    total_tokens = safe_int(getattr(meta, "total_token_count", 0))
    if total_tokens == 0:
        total_tokens = input_tokens + output_tokens + thought_tokens
    usage = TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
        cache_read_tokens=cache_read_tokens,
        total_tokens=total_tokens,
    )
    return usage if usage.has_data() else None


def _extract_interaction_usage(usage_obj: Any) -> Optional[TokenUsage]:
    if usage_obj is None:
        return None
    input_tokens = safe_int(
        _get_field(usage_obj, "total_input_tokens")
        or _get_field(usage_obj, "input_tokens")
        or _get_field(usage_obj, "prompt_token_count")
    )
    output_tokens = safe_int(
        _get_field(usage_obj, "total_output_tokens")
        or _get_field(usage_obj, "output_tokens")
        or _get_field(usage_obj, "candidates_token_count")
    )
    thought_tokens = safe_int(
        _get_field(usage_obj, "total_thought_tokens")
        or _get_field(usage_obj, "thought_tokens")
        or _get_field(usage_obj, "thoughts_token_count")
    )
    cache_read_tokens = safe_int(
        _get_field(usage_obj, "total_cached_tokens")
        or _get_field(usage_obj, "cached_tokens")
        or _get_field(usage_obj, "cached_content_token_count")
    )
    total_tokens = safe_int(_get_field(usage_obj, "total_tokens"))
    if total_tokens == 0:
        total_tokens = input_tokens + output_tokens + thought_tokens
    usage = TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
        cache_read_tokens=cache_read_tokens,
        total_tokens=total_tokens,
    )
    return usage if usage.has_data() else None


def _schema_to_json_dict(schema: Any) -> Dict[str, Any]:
    """
    Converts a Google GenAI Schema, Vimini Schema, or dict into a standard
    JSON schema dictionary for the Gemini Interactions API.
    """
    if schema is None:
        return {"type": "object", "properties": {}}
    if isinstance(schema, dict):
        res = dict(schema)
        if "type" in res:
            res["type"] = str(res["type"]).lower().split(".")[-1]
        if "properties" in res and isinstance(res["properties"], dict):
            res["properties"] = {
                k: _schema_to_json_dict(v) for k, v in res["properties"].items()
            }
        if "items" in res and res["items"] is not None:
            res["items"] = _schema_to_json_dict(res["items"])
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
        res["properties"] = {k: _schema_to_json_dict(v) for k, v in properties.items()}
    required = getattr(schema, "required", None)
    if required and isinstance(required, list):
        res["required"] = list(required)
    enum = getattr(schema, "enum", None)
    if enum and isinstance(enum, list):
        res["enum"] = list(enum)
    items = getattr(schema, "items", None)
    if items is not None:
        res["items"] = _schema_to_json_dict(items)
    if res.get("type") == "object":
        res.setdefault("properties", {})
    return res


def _to_genai_interaction_tools(tools: Any) -> Optional[List[Dict[str, Any]]]:
    """
    Converts tool declarations into Gemini Interactions API function tool dicts:
    [{"type": "function", "name": ..., "description": ..., "parameters": ...}].
    """
    if not tools:
        return None
    result: List[Dict[str, Any]] = []
    tool_list = tools if isinstance(tools, (list, tuple)) else [tools]
    for t in tool_list:
        if isinstance(t, dict):
            if t.get("type") == "function" and isinstance(t.get("function"), dict):
                fn = t["function"]
                result.append(
                    {
                        "type": "function",
                        "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "parameters": _schema_to_json_dict(fn.get("parameters")),
                    }
                )
            elif t.get("type") == "function" and "name" in t:
                result.append(
                    {
                        "type": "function",
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": _schema_to_json_dict(t.get("parameters")),
                    }
                )
            elif "name" in t:
                result.append(
                    {
                        "type": "function",
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": _schema_to_json_dict(t.get("parameters")),
                    }
                )
        elif hasattr(t, "function_declarations") and t.function_declarations:
            for fd in t.function_declarations:
                result.append(
                    {
                        "type": "function",
                        "name": fd.name,
                        "description": getattr(fd, "description", "") or "",
                        "parameters": _schema_to_json_dict(
                            getattr(fd, "parameters", None)
                        ),
                    }
                )
        elif hasattr(t, "name"):
            result.append(
                {
                    "type": "function",
                    "name": t.name,
                    "description": getattr(t, "description", "") or "",
                    "parameters": _schema_to_json_dict(getattr(t, "parameters", None)),
                }
            )
    return result if result else None


def _is_interactions_unsupported_error(err: Exception) -> bool:
    if isinstance(err, (AttributeError, NotImplementedError, TypeError)):
        return True
    code = getattr(err, "code", None) or getattr(err, "status_code", None)
    if code in (400, 404, 405, 422, 501):
        return True
    lower = str(err).lower()
    if any(token in lower for token in ("401", "403", "429", "500", "502", "503")):
        return False
    return any(
        token in lower
        for token in (
            "400",
            "404",
            "405",
            "422",
            "501",
            "not found",
            "not supported",
            "unsupported",
            "unimplemented",
        )
    )


def _is_expired_interaction_id_error(err: Exception) -> bool:
    code = getattr(err, "code", None) or getattr(err, "status_code", None)
    lower = str(err).lower()
    is_client_err = code in (400, 404) or "400" in lower or "404" in lower
    if not is_client_err:
        return False
    return any(
        token in lower
        for token in (
            "previous_interaction_id",
            "interaction not found",
            "not found",
            "expired",
            "does not exist",
        )
    )


def _to_genai_schema(schema: Any) -> Any:
    if schema is None:
        return types.Schema(type=types.Type.OBJECT)
    if isinstance(schema, types.Schema):
        return schema
    if isinstance(schema, Schema):
        type_str = str(schema.type).upper().split(".")[-1]
        genai_type = getattr(types.Type, type_str, types.Type.OBJECT)
        props = None
        if schema.properties:
            props = {k: _to_genai_schema(v) for k, v in schema.properties.items()}
        items = None
        if schema.items:
            items = _to_genai_schema(schema.items)
        return types.Schema(
            type=genai_type,
            description=schema.description,
            properties=props,
            required=schema.required,
            enum=schema.enum,
            items=items,
        )
    if isinstance(schema, dict):
        type_val = schema.get("type", "object")
        type_str = str(type_val).upper().split(".")[-1]
        genai_type = getattr(types.Type, type_str, types.Type.OBJECT)
        props = None
        if "properties" in schema and isinstance(schema["properties"], dict):
            props = {k: _to_genai_schema(v) for k, v in schema["properties"].items()}
        items = None
        if "items" in schema:
            items = _to_genai_schema(schema["items"])
        return types.Schema(
            type=genai_type,
            description=schema.get("description"),
            properties=props,
            required=schema.get("required"),
            enum=schema.get("enum"),
            items=items,
        )
    return types.Schema(type=types.Type.OBJECT)


def _to_genai_tools(tools: Any) -> Optional[List[Any]]:
    if not tools:
        return None
    genai_tools = []
    tool_list = tools if isinstance(tools, (list, tuple)) else [tools]
    for t in tool_list:
        if isinstance(t, types.Tool):
            genai_tools.append(t)
        elif isinstance(t, Tool):
            fds = []
            for fd in t.function_declarations:
                if isinstance(fd, types.FunctionDeclaration):
                    fds.append(fd)
                else:
                    fds.append(
                        types.FunctionDeclaration(
                            name=fd.name,
                            description=fd.description or "",
                            parameters=_to_genai_schema(fd.parameters),
                        )
                    )
            genai_tools.append(types.Tool(function_declarations=fds))
        elif isinstance(t, FunctionDeclaration):
            genai_tools.append(
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name=t.name,
                            description=t.description or "",
                            parameters=_to_genai_schema(t.parameters),
                        )
                    ]
                )
            )
        elif isinstance(t, types.FunctionDeclaration):
            genai_tools.append(types.Tool(function_declarations=[t]))
        elif isinstance(t, dict):
            if t.get("type") == "function" and "function" in t:
                fn = t["function"]
                genai_tools.append(
                    types.Tool(
                        function_declarations=[
                            types.FunctionDeclaration(
                                name=fn.get("name", ""),
                                description=fn.get("description", ""),
                                parameters=_to_genai_schema(fn.get("parameters")),
                            )
                        ]
                    )
                )
            elif "name" in t:
                genai_tools.append(
                    types.Tool(
                        function_declarations=[
                            types.FunctionDeclaration(
                                name=t["name"],
                                description=t.get("description", ""),
                                parameters=_to_genai_schema(t.get("parameters")),
                            )
                        ]
                    )
                )
    return genai_tools if genai_tools else None


class GenAIChatSession(BaseChatSession):
    def __init__(
        self,
        genai_client,
        model: str,
        config: Optional[Any] = None,
        history: Optional[Any] = None,
        backend: Optional["GenAIBackend"] = None,
        system_instruction: Optional[str] = None,
        interaction_tools: Optional[List[Dict[str, Any]]] = None,
        use_interactions_api: bool = False,
    ):
        self.client = genai_client
        self.model = model
        self.config = config
        self.backend = backend
        self.system_instruction = system_instruction
        self.interaction_tools = interaction_tools
        self._use_interactions_api = bool(use_interactions_api and not history)
        self._last_interaction_id: Optional[str] = None
        self._shadow_history: List[Any] = []
        self._session_mode = (
            "stateful (interactions)" if self._use_interactions_api else "stateless"
        )
        self.session = None
        if not self._use_interactions_api:
            self.session = self._create_stateless_session(history=history)

    def _create_stateless_session(self, history: Optional[Any] = None):
        kwargs: Dict[str, Any] = {"model": self.model}
        if self.config is not None:
            kwargs["config"] = self.config
        if history is not None:
            kwargs["history"] = history
        return self.client.chats.create(**kwargs)

    def has_history(self) -> bool:
        return True

    def get_session_mode(self) -> str:
        return self._session_mode

    def get_history(self) -> List[Any]:
        if self._use_interactions_api and self.session is None:
            return list(self._shadow_history)
        if self.session is not None and hasattr(self.session, "get_history"):
            try:
                return self.session.get_history()
            except Exception as e:
                logger.warning(f"Error getting GenAI chat history: {e}")
        return list(self._shadow_history)

    def get_history_stats(self) -> Dict[str, Any]:
        history = self.get_history() or []
        role_counts: Dict[str, int] = {}
        approx_chars = 0
        for item in history:
            role = (
                item.get("role")
                if isinstance(item, dict)
                else getattr(item, "role", None)
            )
            role_key = str(role) if role else "unknown"
            role_counts[role_key] = role_counts.get(role_key, 0) + 1
            approx_chars += measure_payload_chars(item)
        return {
            "message_count": len(history),
            "approx_chars": approx_chars,
            "role_counts": role_counts,
        }

    def _build_interaction_input_and_shadow_entry(self, prompt_or_tool_responses: Any):
        if isinstance(prompt_or_tool_responses, str):
            shadow_entry = types.Content(
                role="user",
                parts=[types.Part.from_text(text=prompt_or_tool_responses)],
            )
            return prompt_or_tool_responses, shadow_entry
        if isinstance(prompt_or_tool_responses, ToolResponse):
            prompt_or_tool_responses = [prompt_or_tool_responses]
        if isinstance(prompt_or_tool_responses, list):
            interaction_items = []
            shadow_parts = []
            for i, item in enumerate(prompt_or_tool_responses):
                if isinstance(item, ToolResponse):
                    call_id = item.call_id or f"call_{i}"
                    resp_dict = (
                        item.response
                        if isinstance(item.response, dict)
                        else {"result": item.response}
                    )
                    interaction_items.append(
                        {
                            "type": "function_result",
                            "name": item.name,
                            "call_id": call_id,
                            "result": item.response
                            if isinstance(item.response, (dict, str))
                            else str(item.response),
                        }
                    )
                    shadow_parts.append(
                        types.Part.from_function_response(
                            name=item.name, response=resp_dict
                        )
                    )
                elif isinstance(item, str):
                    interaction_items.append({"type": "text", "text": item})
                    shadow_parts.append(types.Part.from_text(text=item))
                else:
                    interaction_items.append(item)
                    shadow_parts.append(types.Part.from_text(text=str(item)))
            shadow_entry = types.Content(role="user", parts=shadow_parts)
            return interaction_items, shadow_entry
        text_val = str(prompt_or_tool_responses)
        shadow_entry = types.Content(
            role="user", parts=[types.Part.from_text(text=text_val)]
        )
        return text_val, shadow_entry

    @staticmethod
    def _extract_thought_text(delta: Any) -> str:
        raw_thought = _get_field(delta, "thought")
        if isinstance(raw_thought, str) and raw_thought:
            return raw_thought
        raw_text = _get_field(delta, "text")
        if isinstance(raw_text, str) and raw_text:
            return raw_text
        content = _get_field(delta, "content")
        if content is not None:
            c_text = _get_field(content, "text")
            if isinstance(c_text, str) and c_text:
                return c_text
        summary = _get_field(delta, "summary")
        if isinstance(summary, list):
            parts = [str(_get_field(part, "text") or "") for part in summary]
            joined = "".join(parts)
            if joined:
                return joined
        return ""

    @staticmethod
    def _merge_streamed_function_name(current: str, incoming: str) -> str:
        if not incoming:
            return current or ""
        if not current or incoming == current:
            return incoming
        if incoming.startswith(current):
            return incoming
        return current + incoming

    @staticmethod
    def _apply_partial_args(target: Dict[str, Any], partial_args: List[Any]) -> None:
        """
        Applies Gemini streaming partial_args / partial_arguments entries
        (e.g. json_path='$.filepath', string_value='...') into target dict.
        """
        token_re = re.compile(r"\.([^.\[\]]+)|\[(\d+)\]")
        for item in partial_args:
            json_path = _get_field(item, "json_path")
            if not isinstance(json_path, str) or not json_path:
                continue
            path_str = json_path[1:] if json_path.startswith("$") else json_path
            tokens = []
            for m in token_re.finditer(path_str):
                if m.group(1) is not None:
                    tokens.append(m.group(1))
                elif m.group(2) is not None:
                    tokens.append(int(m.group(2)))
            if not tokens:
                continue

            str_val = _get_field(item, "string_value")
            num_val = _get_field(item, "number_value")
            bool_val = _get_field(item, "bool_value")
            null_val = _get_field(item, "null_value")
            raw_val = _get_field(item, "value")

            if isinstance(str_val, str):
                is_string = True
                val: Any = str_val
            elif isinstance(bool_val, bool):
                is_string = False
                val = bool_val
            elif isinstance(num_val, (int, float)) and not isinstance(num_val, bool):
                is_string = False
                val = num_val
            elif null_val is not None and null_val is not False:
                is_string = False
                val = None
            elif raw_val is not None:
                is_string = isinstance(raw_val, str)
                val = raw_val
            else:
                continue

            container: Any = target
            for idx, tok in enumerate(tokens[:-1]):
                nxt = tokens[idx + 1]
                if isinstance(tok, str):
                    if tok not in container or not isinstance(
                        container[tok], (dict, list)
                    ):
                        container[tok] = [] if isinstance(nxt, int) else {}
                    container = container[tok]
                elif isinstance(tok, int) and isinstance(container, list):
                    while len(container) <= tok:
                        container.append([] if isinstance(nxt, int) else {})
                    container = container[tok]

            leaf = tokens[-1]
            if isinstance(leaf, str) and isinstance(container, dict):
                if is_string and isinstance(container.get(leaf), str):
                    container[leaf] += val
                else:
                    container[leaf] = val
            elif isinstance(leaf, int) and isinstance(container, list):
                while len(container) <= leaf:
                    container.append(None)
                if is_string and isinstance(container[leaf], str):
                    container[leaf] += val
                else:
                    container[leaf] = val

    def _send_interactions_stream(
        self, interaction_input: Any, shadow_user_entry: Any
    ) -> Iterator[StreamChunk]:
        model_name = (
            self.model[len("models/") :]
            if isinstance(self.model, str) and self.model.startswith("models/")
            else self.model
        )
        kwargs: Dict[str, Any] = {
            "model": model_name,
            "input": interaction_input,
            "stream": True,
            "store": True,
        }
        if self.system_instruction:
            kwargs["system_instruction"] = self.system_instruction
        if self.interaction_tools:
            kwargs["tools"] = self.interaction_tools
        if self._last_interaction_id:
            kwargs["previous_interaction_id"] = self._last_interaction_id

        logger.info(
            f"GenAIChatSession: interactions.create (model={model_name}, "
            f"chained={bool(self._last_interaction_id)})"
        )
        response_stream = self.client.interactions.create(**kwargs)

        accumulated_text = ""
        candidate_interaction_id: Optional[str] = None
        completed_interaction_id: Optional[str] = None
        interaction_status: Optional[str] = None
        final_usage: Optional[TokenUsage] = None
        pending_function_calls: Dict[int, Dict[str, Any]] = {}
        call_id_to_index: Dict[str, int] = {}
        next_synthetic_index = 0
        active_fn_index: Optional[int] = None
        event_type_counts: Dict[str, int] = {}
        last_event_repr: str = ""

        def _get_or_create_fn_entry(
            step_idx: Optional[int], call_id: Optional[str]
        ) -> Dict[str, Any]:
            nonlocal next_synthetic_index
            resolved_idx = step_idx
            if resolved_idx is None and call_id and call_id in call_id_to_index:
                resolved_idx = call_id_to_index[call_id]
            if resolved_idx is None:
                while next_synthetic_index in pending_function_calls:
                    next_synthetic_index += 1
                resolved_idx = next_synthetic_index
                next_synthetic_index += 1
            if resolved_idx not in pending_function_calls:
                pending_function_calls[resolved_idx] = {
                    "call_id": None,
                    "name": "",
                    "args_dict": None,
                    "args_str": "",
                }
            entry = pending_function_calls[resolved_idx]
            if call_id:
                entry["call_id"] = call_id
                call_id_to_index[call_id] = resolved_idx
            return entry

        def _record_function_call(
            obj: Any,
            step_idx: Optional[int] = None,
            is_final: bool = False,
            reconcile_streamed: bool = False,
            reconciled_indices: Optional[set] = None,
        ) -> None:
            nonlocal active_fn_index
            obj_type = str(_get_field(obj, "type") or "")
            raw_id = _get_field(obj, "id") or _get_field(obj, "call_id")
            call_id = str(raw_id) if raw_id else None
            raw_name = _get_field(obj, "name")
            name = str(raw_name) if isinstance(raw_name, str) else ""
            raw_args = _get_field(obj, "arguments")
            if raw_args is None:
                raw_args = _get_field(obj, "args")
            if raw_args is None:
                raw_args = _get_field(obj, "arguments_delta")
            if raw_args is None and obj_type in (
                "arguments_delta",
                "function_call_arguments",
                "function_call_arguments_delta",
            ):
                raw_args = _get_field(obj, "delta")
                if raw_args is None:
                    raw_args = _get_field(obj, "text")
            partial_args = _get_field(obj, "partial_arguments")
            if partial_args is None:
                partial_args = _get_field(obj, "partial_args")
            if not isinstance(partial_args, list):
                partial_args = None

            has_non_empty_args = False
            if isinstance(raw_args, dict):
                has_non_empty_args = len(raw_args) > 0
            elif isinstance(raw_args, str):
                # Preserve whitespace/newline-only chunks in streamed JSON strings
                has_non_empty_args = (
                    bool(raw_args) if not is_final else bool(raw_args.strip())
                )
            elif partial_args:
                has_non_empty_args = True

            # Ignore empty placeholder events (e.g. step.start / step.stop /
            # content.start with only type="function_call" and no id/name/args).
            if not name and not call_id and not has_non_empty_args:
                return

            effective_idx = step_idx
            if call_id and call_id in call_id_to_index:
                effective_idx = call_id_to_index[call_id]
            elif (
                effective_idx is None
                and not name
                and not call_id
                and has_non_empty_args
            ):
                if (
                    active_fn_index is not None
                    and active_fn_index in pending_function_calls
                ):
                    effective_idx = active_fn_index
                elif pending_function_calls:
                    effective_idx = max(pending_function_calls.keys())
            elif reconcile_streamed and name:
                for existing_idx in sorted(pending_function_calls.keys()):
                    if (
                        reconciled_indices is not None
                        and existing_idx in reconciled_indices
                    ):
                        continue
                    existing = pending_function_calls[existing_idx]
                    if existing.get("name") == name and (
                        not existing.get("call_id")
                        or not call_id
                        or existing.get("call_id") == call_id
                    ):
                        effective_idx = existing_idx
                        break
                else:
                    effective_idx = None

            entry = _get_or_create_fn_entry(effective_idx, call_id)
            for idx_key, ent in pending_function_calls.items():
                if ent is entry:
                    if not is_final:
                        active_fn_index = idx_key
                    if reconciled_indices is not None:
                        reconciled_indices.add(idx_key)
                    break

            if name:
                if is_final:
                    entry["name"] = name
                else:
                    entry["name"] = self._merge_streamed_function_name(
                        entry.get("name", ""), name
                    )
            if isinstance(raw_args, dict) and raw_args:
                if is_final or entry["args_dict"] is None:
                    entry["args_dict"] = dict(raw_args)
                else:
                    entry["args_dict"].update(raw_args)
            elif isinstance(raw_args, str) and raw_args:
                if is_final:
                    # Do not let an empty placeholder ("{}") on stop/complete
                    # overwrite previously streamed arguments.
                    if raw_args.strip() and (
                        raw_args.strip() != "{}"
                        or not (entry.get("args_str") or "").strip()
                    ):
                        entry["args_str"] = raw_args
                else:
                    current_str = entry.get("args_str") or ""
                    if current_str.strip() == "{}" and raw_args.lstrip().startswith(
                        "{"
                    ):
                        entry["args_str"] = raw_args
                    else:
                        entry["args_str"] = current_str + raw_args

            if partial_args:
                if entry["args_dict"] is None:
                    entry["args_dict"] = {}
                self._apply_partial_args(entry["args_dict"], partial_args)

        def _handle_step_or_delta(
            obj: Any,
            allow_text: bool = True,
            step_idx: Optional[int] = None,
            is_final: bool = False,
            reconcile_streamed: bool = False,
            reconciled_indices: Optional[set] = None,
        ) -> Iterator[StreamChunk]:
            nonlocal accumulated_text
            if obj is None:
                return
            obj_type = str(_get_field(obj, "type") or "")
            if obj_type == "text":
                if allow_text:
                    text_chunk = _get_field(obj, "text") or ""
                    if isinstance(text_chunk, str) and text_chunk:
                        accumulated_text += text_chunk
                        yield StreamChunk(text=text_chunk)
            elif obj_type in ("thought", "thought_summary"):
                thought_chunk = self._extract_thought_text(obj)
                if thought_chunk:
                    yield StreamChunk(thought=thought_chunk)
            elif obj_type in (
                "function_call",
                "arguments_delta",
                "function_call_arguments",
                "function_call_arguments_delta",
            ) or (
                not obj_type
                and any(
                    _get_field(obj, k) is not None
                    for k in (
                        "arguments",
                        "args",
                        "arguments_delta",
                        "partial_arguments",
                        "partial_args",
                    )
                )
            ):
                _record_function_call(
                    obj,
                    step_idx=step_idx,
                    is_final=is_final,
                    reconcile_streamed=reconcile_streamed,
                    reconciled_indices=reconciled_indices,
                )

        def _process_interaction_outputs(interaction: Any) -> Iterator[StreamChunk]:
            nonlocal \
                accumulated_text, \
                completed_interaction_id, \
                interaction_status, \
                final_usage
            iid = _get_field(interaction, "id")
            if iid:
                completed_interaction_id = str(iid)
            elif candidate_interaction_id:
                completed_interaction_id = candidate_interaction_id
            status_val = _get_field(interaction, "status")
            if status_val:
                interaction_status = str(status_val)
            parsed_usage = _extract_interaction_usage(_get_field(interaction, "usage"))
            if parsed_usage is not None:
                final_usage = parsed_usage
            if interaction_status in ("failed", "cancelled"):
                err = _get_field(interaction, "error")
                if err is None:
                    errs = _get_field(interaction, "errors")
                    if isinstance(errs, list) and errs:
                        err = errs[0]
                err_msg = _get_field(err, "message") or err or interaction_status
                raise RuntimeError(
                    f"GenAI Interactions status={interaction_status}: {err_msg}"
                )
            outputs = (
                _get_field(interaction, "outputs")
                or _get_field(interaction, "steps")
                or []
            )
            had_streamed_text = bool(accumulated_text)
            had_streamed_calls = bool(pending_function_calls)
            reconciled_indices = set()
            for out_idx, out in enumerate(outputs):
                yield from _handle_step_or_delta(
                    out,
                    allow_text=not had_streamed_text,
                    step_idx=None if had_streamed_calls else out_idx,
                    is_final=True,
                    reconcile_streamed=had_streamed_calls,
                    reconciled_indices=reconciled_indices,
                )

        def _extract_step_index(event: Any) -> Optional[int]:
            idx = _get_field(event, "index")
            if isinstance(idx, int) and not isinstance(idx, bool):
                return idx
            return None

        # Handle non-streaming Interaction Pydantic model directly (iterating a
        # Pydantic BaseModel yields (field_name, value) tuples instead of events).
        is_direct_interaction = (
            not hasattr(response_stream, "__next__")
            and not isinstance(response_stream, (list, tuple))
            and (
                _get_field(response_stream, "outputs") is not None
                or _get_field(response_stream, "steps") is not None
                or _get_field(response_stream, "status") is not None
            )
        )

        if is_direct_interaction:
            event_type_counts["direct_interaction"] = 1
            yield from _process_interaction_outputs(response_stream)
        else:
            try:
                for event in response_stream:
                    event_type = str(
                        _get_field(event, "event_type")
                        or _get_field(event, "type")
                        or ""
                    )
                    ev_key = event_type or type(event).__name__
                    event_type_counts[ev_key] = event_type_counts.get(ev_key, 0) + 1
                    last_event_repr = repr(event)[:300]

                    if event_type in ("interaction.start", "interaction.created"):
                        interaction = _get_field(event, "interaction")
                        iid = _get_field(interaction, "id")
                        if iid:
                            candidate_interaction_id = str(iid)

                    elif event_type == "interaction.status_update":
                        status_val = _get_field(event, "status")
                        if status_val:
                            interaction_status = str(status_val)
                        iid = _get_field(event, "interaction_id")
                        if iid and not candidate_interaction_id:
                            candidate_interaction_id = str(iid)
                        if interaction_status in ("failed", "cancelled"):
                            err = _get_field(event, "error")
                            err_msg = (
                                _get_field(err, "message") or err or interaction_status
                            )
                            raise RuntimeError(
                                f"GenAI Interactions status={interaction_status}: {err_msg}"
                            )

                    elif event_type in ("content.delta", "step.delta"):
                        delta = (
                            _get_field(event, "delta")
                            or _get_field(event, "step")
                            or _get_field(event, "content")
                        )
                        yield from _handle_step_or_delta(
                            delta,
                            allow_text=True,
                            step_idx=_extract_step_index(event),
                            is_final=False,
                        )

                    elif event_type in (
                        "content.start",
                        "content.stop",
                        "step.start",
                        "step.stop",
                    ):
                        content = (
                            _get_field(event, "step")
                            or _get_field(event, "content")
                            or _get_field(event, "delta")
                        )
                        c_type = str(_get_field(content, "type") or "")
                        ev_step_idx = _extract_step_index(event)
                        if event_type in ("content.start", "step.start") and (
                            c_type == "function_call" and ev_step_idx is not None
                        ):
                            active_fn_index = ev_step_idx
                        if c_type == "function_call":
                            yield from _handle_step_or_delta(
                                content,
                                allow_text=False,
                                step_idx=ev_step_idx,
                                is_final=event_type in ("content.stop", "step.stop"),
                            )
                        if event_type in ("content.stop", "step.stop"):
                            stop_usage = _extract_interaction_usage(
                                _get_field(event, "usage")
                                or _get_field(event, "step_usage")
                            )
                            if stop_usage is not None and final_usage is None:
                                final_usage = stop_usage
                            if ev_step_idx is None or ev_step_idx == active_fn_index:
                                active_fn_index = None

                    elif event_type in (
                        "interaction.complete",
                        "interaction.completed",
                        "interaction.requires_action",
                    ):
                        interaction = _get_field(event, "interaction")
                        if interaction is not None:
                            yield from _process_interaction_outputs(interaction)
                        elif candidate_interaction_id:
                            completed_interaction_id = candidate_interaction_id
                        break

                    elif event_type in (
                        "error",
                        "interaction.error",
                        "interaction.failed",
                    ):
                        err = _get_field(event, "error") or _get_field(event, "message")
                        err_msg = _get_field(err, "message") or err
                        raise RuntimeError(
                            f"GenAI Interactions error: {err_msg or 'Unknown error'}"
                        )
            finally:
                close_fn = getattr(response_stream, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

        tool_calls: List[ToolCall] = []
        emitted_call_ids = set()
        for idx in sorted(pending_function_calls.keys()):
            fn_entry = pending_function_calls[idx]
            fn_name = (fn_entry.get("name") or "").strip()
            if not fn_name:
                continue
            call_id = fn_entry.get("call_id")
            if call_id and call_id in emitted_call_ids:
                continue
            if call_id:
                emitted_call_ids.add(call_id)
            if isinstance(fn_entry.get("args_dict"), dict) and fn_entry["args_dict"]:
                args_dict = dict(fn_entry["args_dict"])
            else:
                args_str = fn_entry.get("args_str") or ""
                if args_str.strip():
                    try:
                        parsed = json.loads(args_str)
                        args_dict = (
                            parsed if isinstance(parsed, dict) else {"input": parsed}
                        )
                    except Exception:
                        args_dict = {"raw": args_str}
                elif isinstance(fn_entry.get("args_dict"), dict):
                    args_dict = dict(fn_entry["args_dict"])
                else:
                    args_dict = {}
            tool_calls.append(ToolCall(name=fn_name, args=args_dict, call_id=call_id))

        if (
            not completed_interaction_id
            and candidate_interaction_id
            and (accumulated_text or tool_calls)
            and interaction_status not in ("failed", "cancelled")
        ):
            completed_interaction_id = candidate_interaction_id

        tc_summary = [(tc.name, sorted(tc.args.keys())) for tc in tool_calls]
        logger.info(
            f"GenAIChatSession: interaction finished (resp_type={type(response_stream).__name__}, "
            f"id={completed_interaction_id}, status={interaction_status}, "
            f"events={event_type_counts}, text_chars={len(accumulated_text)}, "
            f"tool_calls={len(tool_calls)}, calls={tc_summary})"
        )

        if not accumulated_text and not tool_calls:
            logger.warning(
                f"GenAIChatSession: interactions.create returned no text or tool calls "
                f"(resp_type={type(response_stream).__name__}, id={completed_interaction_id}, "
                f"status={interaction_status}, events={event_type_counts}, "
                f"last_event={last_event_repr})"
            )
            if self._last_interaction_id is None:
                raise RuntimeError(
                    "GenAI Interactions returned empty response (unsupported)"
                )

        if completed_interaction_id:
            self._last_interaction_id = completed_interaction_id
            self._session_mode = "stateful (interactions)"

        if tool_calls:
            yield StreamChunk(tool_calls=tool_calls, usage=final_usage)
        elif final_usage is not None:
            yield StreamChunk(usage=final_usage)

        self._shadow_history.append(shadow_user_entry)
        model_parts = []
        if accumulated_text:
            model_parts.append(types.Part.from_text(text=accumulated_text))
        for tc in tool_calls:
            model_parts.append(
                types.Part(function_call=types.FunctionCall(name=tc.name, args=tc.args))
            )
        if model_parts:
            self._shadow_history.append(types.Content(role="model", parts=model_parts))

    def _send_stateless_stream(
        self, prompt_or_tool_responses: Any
    ) -> Iterator[StreamChunk]:
        if self.session is None:
            self.session = self._create_stateless_session()
        call_arg = prompt_or_tool_responses
        if isinstance(prompt_or_tool_responses, list):
            converted = []
            for item in prompt_or_tool_responses:
                if isinstance(item, ToolResponse):
                    resp_dict = (
                        item.response
                        if isinstance(item.response, dict)
                        else {"result": item.response}
                    )
                    converted.append(
                        types.Part.from_function_response(
                            name=item.name, response=resp_dict
                        )
                    )
                else:
                    converted.append(item)
            call_arg = converted

        response_stream = self.session.send_message_stream(call_arg)
        for chunk in response_stream:
            text = ""
            thought = ""
            tool_calls = []
            usage = _extract_genai_usage(chunk)

            if (
                getattr(chunk, "candidates", None)
                and chunk.candidates
                and getattr(chunk.candidates[0], "content", None)
                and getattr(chunk.candidates[0].content, "parts", None)
            ):
                for part in chunk.candidates[0].content.parts:
                    if hasattr(part, "function_call") and part.function_call:
                        fc = part.function_call
                        args_dict = dict(fc.args) if getattr(fc, "args", None) else {}
                        tool_calls.append(
                            ToolCall(
                                name=fc.name,
                                args=args_dict,
                                call_id=getattr(fc, "id", None),
                            )
                        )
                    elif getattr(part, "thought", False):
                        thought += getattr(part, "text", "") or ""
                    elif hasattr(part, "text") and part.text:
                        text += part.text
            elif getattr(chunk, "text", None):
                text += chunk.text

            yield StreamChunk(
                text=text, thought=thought, tool_calls=tool_calls, usage=usage
            )

    def send_message_stream(
        self, prompt_or_tool_responses: Any
    ) -> Iterator[StreamChunk]:
        if (
            self._use_interactions_api
            and self._last_interaction_id is None
            and self.backend is not None
            and not self.backend._supports_interactions_api
        ):
            self._use_interactions_api = False
            self._session_mode = "stateless"
            self.session = self._create_stateless_session()

        if self._use_interactions_api:
            interaction_input, shadow_user_entry = (
                self._build_interaction_input_and_shadow_entry(prompt_or_tool_responses)
            )
            chunks_yielded = False
            try:
                for chunk in self._send_interactions_stream(
                    interaction_input, shadow_user_entry
                ):
                    chunks_yielded = True
                    yield chunk
                return
            except Exception as e:
                if not chunks_yielded:
                    if (
                        self._last_interaction_id is None
                        and _is_interactions_unsupported_error(e)
                    ):
                        logger.info(
                            "GenAI Interactions API unavailable or rejected; "
                            "falling back to stateless chats.create()."
                        )
                        if self.backend is not None:
                            self.backend._supports_interactions_api = False
                        self._use_interactions_api = False
                        self._session_mode = "stateless"
                        self.session = self._create_stateless_session(
                            history=list(self._shadow_history) or None
                        )
                        yield from self._send_stateless_stream(prompt_or_tool_responses)
                        return
                    if (
                        self._last_interaction_id is not None
                        and _is_expired_interaction_id_error(e)
                    ):
                        logger.warning(
                            "GenAI previous_interaction_id rejected or expired; "
                            "falling back to stateless chats.create() with shadow history."
                        )
                        self._use_interactions_api = False
                        self._last_interaction_id = None
                        self._session_mode = "stateless"
                        self.session = self._create_stateless_session(
                            history=list(self._shadow_history) or None
                        )
                        yield from self._send_stateless_stream(prompt_or_tool_responses)
                        return
                raise

        yield from self._send_stateless_stream(prompt_or_tool_responses)


class GenAIBackend(BaseClient):
    def __init__(
        self,
        api_key: Optional[str] = None,
        api_key_file: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        use_stateful_api: Optional[bool] = None,
    ):
        if not api_key:
            api_key = load_api_key(config=config, api_key_file=api_key_file)
        self.client = get_client(api_key=api_key)
        self._last_usage: Optional[TokenUsage] = None
        self.use_stateful_api: bool = resolve_use_stateful_api(
            explicit=use_stateful_api, backend_config=config
        )
        self._supports_interactions_api: bool = bool(
            self.use_stateful_api and _client_supports_interactions(self.client)
        )

    def list_models(self) -> List[Dict[str, Any]]:
        models_iter = self.client.models.list()
        models = []
        for m in models_iter:
            actions = (
                getattr(m, "supported_actions", None)
                or getattr(m, "supported_generation_methods", None)
                or []
            )
            if isinstance(actions, (list, tuple, set)):
                actions = list(actions)
            else:
                actions = []
            models.append(
                {
                    "name": m.name,
                    "display_name": getattr(m, "display_name", m.name),
                    "description": getattr(m, "description", "") or "",
                    "supported_actions": actions,
                }
            )
        return models

    def generate_content(
        self,
        prompt: str,
        model: str,
        system_instruction: Optional[str] = None,
        config: Optional[Any] = None,
    ) -> str:
        if config is None:
            config = create_generation_config(
                disable_function_calling=True,
                system_instruction=system_instruction,
            )
        self._last_usage = None
        response = self.client.models.generate_content(
            model=model, contents=prompt, config=config
        )
        self._last_usage = _extract_genai_usage(response)
        return getattr(response, "text", "") or ""

    def generate_content_stream(
        self,
        prompt: Any,
        model: str,
        system_instruction: Optional[str] = None,
        verbose: bool = False,
        response_schema: Optional[Any] = None,
        config: Optional[Any] = None,
    ) -> Iterator[StreamChunk]:
        if config is None:
            schema_arg = (
                _to_genai_schema(response_schema)
                if response_schema is not None
                else None
            )
            config = create_generation_config(
                verbose=verbose,
                system_instruction=system_instruction,
                response_mime_type="application/json"
                if response_schema is not None
                else None,
                response_schema=schema_arg,
                disable_function_calling=True,
            )
        response_stream = self.client.models.generate_content_stream(
            model=model, contents=prompt, config=config
        )
        for chunk in response_stream:
            text = ""
            thought = ""
            usage = _extract_genai_usage(chunk)
            if (
                getattr(chunk, "candidates", None)
                and chunk.candidates
                and getattr(chunk.candidates[0], "content", None)
                and getattr(chunk.candidates[0].content, "parts", None)
            ):
                for part in chunk.candidates[0].content.parts:
                    if getattr(part, "thought", False):
                        thought += getattr(part, "text", "") or ""
                    elif hasattr(part, "text") and part.text:
                        text += part.text
            elif getattr(chunk, "text", None):
                text += chunk.text
            yield StreamChunk(text=text, thought=thought, usage=usage)

    def create_chat(
        self,
        model: str,
        system_instruction: Optional[str] = None,
        tools: Optional[Any] = None,
        history: Optional[Any] = None,
        verbose: bool = False,
        config: Optional[Any] = None,
    ) -> BaseChatSession:
        if config is None:
            genai_tools = _to_genai_tools(tools)
            config = create_generation_config(
                tools=genai_tools,
                verbose=verbose,
                system_instruction=system_instruction,
                disable_function_calling=genai_tools is None,
            )
        can_use_interactions = bool(
            self.use_stateful_api
            and self._supports_interactions_api
            and not history
            and _client_supports_interactions(self.client)
        )
        interaction_tools = (
            _to_genai_interaction_tools(tools) if can_use_interactions else None
        )
        return GenAIChatSession(
            self.client,
            model=model,
            config=config,
            history=history,
            backend=self,
            system_instruction=system_instruction,
            interaction_tools=interaction_tools,
            use_interactions_api=can_use_interactions,
        )

    def upload_context_files(
        self,
        logger: Any,
        file_paths_to_include: Optional[List[str]] = None,
        project_root: Optional[str] = None,
        buffers: Optional[List[Any]] = None,
        display_cb: Optional[Any] = None,
    ) -> List[Any]:
        from vimini.common.context import upload_context_files

        return (
            upload_context_files(
                logger,
                self.client,
                file_paths_to_include=file_paths_to_include,
                project_root=project_root,
                buffers=buffers,
                display_cb=display_cb,
            )
            or []
        )
