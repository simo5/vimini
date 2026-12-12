import io
import json
import os
import sys
import pytest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from google.genai import types
from vimini.common.backends.base import TokenUsage, ToolCall, ToolResponse
from vimini.common.backends.anthropic_backend import (
    ANTHROPIC_MESSAGE_THREADS_BETA,
    AnthropicBackend,
    AnthropicChatSession,
    convert_schema_to_anthropic,
    convert_tools_to_anthropic,
)
from vimini.common.backends import get_backend


def test_convert_schema_to_anthropic():
    schema = types.Schema(
        type=types.Type.OBJECT,
        description="A test object",
        properties={
            "path": types.Schema(type=types.Type.STRING, description="File path"),
            "count": types.Schema(type=types.Type.INTEGER, enum=["1", "2"]),
        },
        required=["path"],
    )

    converted = convert_schema_to_anthropic(schema)
    assert converted["type"] == "object"
    assert converted["description"] == "A test object"
    assert "path" in converted["properties"]
    assert converted["properties"]["path"]["type"] == "string"
    assert converted["properties"]["path"]["description"] == "File path"
    assert converted["properties"]["count"]["type"] == "integer"
    assert converted["properties"]["count"]["enum"] == ["1", "2"]
    assert converted["required"] == ["path"]


def test_convert_schema_none_and_dict():
    assert convert_schema_to_anthropic(None) == {"type": "object", "properties": {}}

    dict_schema = {"type": "STRING", "description": "test"}
    conv = convert_schema_to_anthropic(dict_schema)
    assert conv["type"] == "string"
    assert conv["description"] == "test"


def test_convert_tools_to_anthropic():
    genai_tool = types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="read_file",
                description="Reads file",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"filepath": types.Schema(type=types.Type.STRING)},
                    required=["filepath"],
                ),
            )
        ]
    )

    anthropic_tools = convert_tools_to_anthropic([genai_tool])
    assert len(anthropic_tools) == 1
    tool = anthropic_tools[0]
    assert tool["name"] == "read_file"
    assert tool["description"] == "Reads file"
    assert tool["input_schema"]["type"] == "object"
    assert "filepath" in tool["input_schema"]["properties"]


def test_convert_tools_dict_and_openai_format():
    dict_tool = {
        "type": "function",
        "function": {
            "name": "test_cmd",
            "description": "Runs test",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    tools = convert_tools_to_anthropic([dict_tool])
    assert len(tools) == 1
    assert tools[0]["name"] == "test_cmd"
    assert tools[0]["description"] == "Runs test"
    assert tools[0]["input_schema"]["type"] == "object"

    anthropic_native_tool = {
        "name": "direct_tool",
        "description": "Direct",
        "input_schema": {"type": "object"},
    }
    tools2 = convert_tools_to_anthropic([anthropic_native_tool])
    assert len(tools2) == 1
    assert tools2[0]["name"] == "direct_tool"
    assert tools2[0]["input_schema"] == {"type": "object"}


def test_anthropic_backend_init():
    backend = AnthropicBackend(
        config={
            "base_url": "https://api.anthropic.com",
            "headers": {"X-Custom": "custom-val"},
            "max_tokens": 8192,
            "thinking_budget_tokens": 2048,
            "anthropic_version": "2023-06-01",
        },
        api_key="sk-ant-test",
    )
    assert backend.base_url == "https://api.anthropic.com"
    assert backend.api_version == "v1"
    assert backend.api_base_url == "https://api.anthropic.com/v1"
    assert backend.api_key == "sk-ant-test"
    assert backend.headers == {"X-Custom": "custom-val"}
    assert backend.max_tokens == 8192
    assert backend.thinking_budget_tokens == 2048
    assert backend.anthropic_version == "2023-06-01"


def test_anthropic_backend_invalid_max_tokens_and_thinking_budget():
    with pytest.raises(ValueError, match="Invalid 'max_tokens'"):
        AnthropicBackend(config={"max_tokens": "not-an-int"})

    with pytest.raises(ValueError, match="Invalid 'max_tokens'"):
        AnthropicBackend(config={"max_tokens": 0})

    with pytest.raises(ValueError, match="Invalid 'max_tokens'"):
        AnthropicBackend(config={"max_tokens": -100})

    with pytest.raises(ValueError, match="Invalid 'max_tokens'"):
        AnthropicBackend(config={"max_tokens": True})

    with pytest.raises(ValueError, match="Invalid 'thinking_budget_tokens'"):
        AnthropicBackend(config={"thinking_budget_tokens": "bad"})

    with pytest.raises(ValueError, match="Invalid 'thinking_budget_tokens'"):
        AnthropicBackend(config={"thinking_budget_tokens": 0})

    with pytest.raises(
        ValueError,
        match="Invalid 'thinking_budget_tokens' \\(512\\): must be at least 1024",
    ):
        AnthropicBackend(config={"max_tokens": 4096, "thinking_budget_tokens": 512})

    with pytest.raises(
        ValueError,
        match="Invalid 'thinking_budget_tokens' \\(4096\\): must be less than 'max_tokens' \\(4096\\)",
    ):
        AnthropicBackend(config={"max_tokens": 4096, "thinking_budget_tokens": 4096})


def test_anthropic_backend_make_request_headers():
    backend = AnthropicBackend(
        base_url="https://api.anthropic.com/v1",
        api_key="secret-ant-key",
        headers={"X-Extra": "extra-val"},
    )

    mock_resp = MagicMock()
    mock_resp.read.return_value = b'{"status": "ok"}'

    with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
        res = backend._make_request("/messages", data={"model": "claude-3-5-sonnet"})
        assert res == {"status": "ok"}

        req = mock_urlopen.call_args[0][0]
        assert req.full_url == "https://api.anthropic.com/v1/messages"
        assert req.headers["X-api-key"] == "secret-ant-key"
        assert req.headers["Anthropic-version"] == "2023-06-01"
        assert req.headers["X-extra"] == "extra-val"
        assert req.headers["Content-type"] == "application/json"


def test_anthropic_backend_make_request_error():
    backend = AnthropicBackend()
    with patch(
        "urllib.request.urlopen",
        side_effect=HTTPError(
            "url", 401, "Unauthorized", {}, io.BytesIO(b"Invalid API Key")
        ),
    ):
        with pytest.raises(
            RuntimeError, match="Anthropic HTTP error 401: Invalid API Key"
        ):
            backend._make_request("/messages")


def test_anthropic_backend_list_models():
    backend = AnthropicBackend()
    mock_data = {
        "data": [
            {
                "id": "claude-3-7-sonnet-20250219",
                "display_name": "Claude 3.7 Sonnet",
                "description": "Anthropic's latest hybrid reasoning model",
            },
            {
                "id": "claude-3-5-haiku-20241022",
                "display_name": "Claude 3.5 Haiku",
            },
        ]
    }

    with patch.object(backend, "_make_request", return_value=mock_data) as mock_req:
        models = backend.list_models()
        mock_req.assert_called_once_with("/models?limit=1000", stream=False)
        assert len(models) == 2
        assert models[0]["name"] == "claude-3-7-sonnet-20250219"
        assert models[0]["display_name"] == "Claude 3.7 Sonnet"
        assert models[0]["description"] == "Anthropic's latest hybrid reasoning model"
        assert models[0]["supported_actions"] == ["generateContent"]

        assert models[1]["name"] == "claude-3-5-haiku-20241022"
        assert models[1]["display_name"] == "Claude 3.5 Haiku"


def test_anthropic_backend_list_models_pagination():
    backend = AnthropicBackend()
    page1 = {
        "data": [
            {"id": "claude-opus-4", "display_name": "Claude Opus 4"},
            {"id": "claude-sonnet-4", "display_name": "Claude Sonnet 4"},
        ],
        "has_more": True,
        "last_id": "claude-sonnet-4",
    }
    page2 = {
        "data": [
            {"id": "claude-3-5-haiku", "display_name": "Claude 3.5 Haiku"},
        ],
        "has_more": False,
        "last_id": "claude-3-5-haiku",
    }

    with patch.object(backend, "_make_request", side_effect=[page1, page2]) as mock_req:
        models = backend.list_models()
        assert len(models) == 3
        assert [m["name"] for m in models] == [
            "claude-opus-4",
            "claude-sonnet-4",
            "claude-3-5-haiku",
        ]
        assert mock_req.call_count == 2
        assert mock_req.call_args_list[0][0][0] == "/models?limit=1000"
        assert (
            mock_req.call_args_list[1][0][0]
            == "/models?limit=1000&after_id=claude-sonnet-4"
        )


def test_anthropic_backend_generate_content():
    backend = AnthropicBackend(
        config={"max_tokens": 8192, "thinking_budget_tokens": 1024}
    )
    mock_resp_data = {
        "content": [
            {
                "type": "text",
                "text": "Hello from Claude!",
            }
        ]
    }

    with patch.object(
        backend, "_make_request", return_value=mock_resp_data
    ) as mock_req:
        text = backend.generate_content(
            "Hello",
            model="claude-3-5-sonnet-20241022",
            system_instruction="Be helpful",
        )
        assert text == "Hello from Claude!"

        payload = mock_req.call_args[1]["data"]
        assert payload["model"] == "claude-3-5-sonnet-20241022"
        assert payload["system"] == "Be helpful"
        assert payload["messages"] == [{"role": "user", "content": "Hello"}]
        assert payload["stream"] is False
        assert payload["thinking"] == {"type": "enabled", "budget_tokens": 1024}


def test_anthropic_backend_generate_content_stream():
    backend = AnthropicBackend()

    sse_lines = [
        b'data: {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}}\n\n',
        b'data: {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Thinking about it..."}}\n\n',
        b'data: {"type": "content_block_stop", "index": 0}\n\n',
        b'data: {"type": "content_block_start", "index": 1, "content_block": {"type": "text"}}\n\n',
        b'data: {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello"}}\n\n',
        b'data: {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": " world"}}\n\n',
        b'data: {"type": "content_block_stop", "index": 1}\n\n',
        b'data: {"type": "message_stop"}\n\n',
    ]
    mock_resp = io.BytesIO(b"".join(sse_lines))

    with patch.object(backend, "_make_request", return_value=mock_resp):
        chunks = list(
            backend.generate_content_stream("Hi", model="claude-3-5-sonnet-20241022")
        )

        assert len(chunks) == 3
        assert chunks[0].thought == "Thinking about it..."
        assert chunks[1].text == "Hello"
        assert chunks[2].text == " world"


def test_anthropic_read_sse_stream_error_event():
    backend = AnthropicBackend()
    sse_lines = [
        b'data: {"type": "error", "error": {"type": "overloaded_error", "message": "Server overloaded"}}\n\n'
    ]
    mock_resp = io.BytesIO(b"".join(sse_lines))

    with pytest.raises(
        RuntimeError, match="Anthropic streaming error: Server overloaded"
    ):
        list(backend._read_sse_stream(mock_resp))


def test_anthropic_chat_session_streaming_and_tools():
    backend = AnthropicBackend(use_stateful_api=False)
    session = backend.create_chat(
        model="claude-3-5-sonnet-20241022",
        system_instruction="System prompt",
        tools=[{"name": "read_file", "parameters": {}}],
    )

    assert isinstance(session, AnthropicChatSession)
    assert session.has_history() is False
    assert session.get_history() == []

    # Stream turn 1: text delta followed by tool_use block
    events_turn1 = [
        {"type": "message_start", "message": {"id": "msg_1", "role": "assistant"}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Let me read the file."},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_01",
                "name": "read_file",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"filepath": "te',
            },
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": 'st.py"}'},
        },
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]

    sse_lines_1 = [f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events_turn1]
    mock_resp1 = io.BytesIO(b"".join(sse_lines_1))

    with patch.object(backend, "_make_request", return_value=mock_resp1):
        chunks = list(session.send_message_stream("Read test.py"))

        assert len(chunks) == 2
        assert chunks[0].text == "Let me read the file."
        assert len(chunks[1].tool_calls) == 1
        tc = chunks[1].tool_calls[0]
        assert tc.name == "read_file"
        assert tc.args == {"filepath": "test.py"}
        assert tc.call_id == "toolu_01"

    # Turn 2: tool response
    events_turn2 = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "The file content is valid."},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_stop"},
    ]
    sse_lines_2 = [f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events_turn2]
    mock_resp2 = io.BytesIO(b"".join(sse_lines_2))

    tool_res = ToolResponse(
        name="read_file", response="print('hello')", call_id="toolu_01"
    )

    with patch.object(backend, "_make_request", return_value=mock_resp2) as mock_req2:
        chunks2 = list(session.send_message_stream([tool_res]))
        assert len(chunks2) == 1
        assert chunks2[0].text == "The file content is valid."

        call_payload = mock_req2.call_args[1]["data"]
        messages = call_payload["messages"]

        # Turn 1 user message
        assert messages[0]["role"] == "user"
        assert messages[0]["content"] == "Read test.py"

        # Turn 1 assistant message with text and tool_use blocks
        assert messages[1]["role"] == "assistant"
        assert len(messages[1]["content"]) == 2
        assert messages[1]["content"][0]["type"] == "text"
        assert messages[1]["content"][1]["type"] == "tool_use"
        assert messages[1]["content"][1]["id"] == "toolu_01"
        assert messages[1]["content"][1]["input"] == {"filepath": "test.py"}

        # Turn 2 user message containing tool_result block
        assert messages[2]["role"] == "user"
        assert len(messages[2]["content"]) == 1
        assert messages[2]["content"][0]["type"] == "tool_result"
        assert messages[2]["content"][0]["tool_use_id"] == "toolu_01"
        assert messages[2]["content"][0]["content"] == "print('hello')"


def test_anthropic_chat_session_thinking_signature_and_redacted_thinking():
    backend = AnthropicBackend(
        config={"max_tokens": 8192, "thinking_budget_tokens": 2048}
    )
    session = backend.create_chat(model="claude-3-7-sonnet-20250219")

    # Block 0: thinking WITH signature -> replayed
    # Block 1: thinking WITHOUT signature -> dropped from history
    # Block 2: redacted_thinking -> echoed back verbatim
    # Block 3: text -> replayed
    events = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "Signed thought."},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig_valid_123"},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "thinking_delta", "thinking": "Unsigned thought."},
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {
                "type": "redacted_thinking",
                "data": "EvkBCg1yZWRhY3RlZF9kYXRh",
            },
        },
        {"type": "content_block_stop", "index": 2},
        {
            "type": "content_block_start",
            "index": 3,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 3,
            "delta": {"type": "text_delta", "text": "Final answer."},
        },
        {"type": "content_block_stop", "index": 3},
        {"type": "message_stop"},
    ]

    mock_resp = io.BytesIO(
        b"".join([f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events])
    )
    with patch.object(backend, "_make_request", return_value=mock_resp) as mock_req:
        chunks = list(session.send_message_stream("Solve this"))
        assert mock_req.call_args[1]["data"]["thinking"] == {
            "type": "enabled",
            "budget_tokens": 2048,
        }
        assert [c.thought for c in chunks if c.thought] == [
            "Signed thought.",
            "Unsigned thought.",
        ]
        assert [c.text for c in chunks if c.text] == ["Final answer."]

    asst_msg = session.messages[-1]
    assert asst_msg["role"] == "assistant"
    assert asst_msg["content"] == [
        {
            "type": "thinking",
            "thinking": "Signed thought.",
            "signature": "sig_valid_123",
        },
        {
            "type": "redacted_thinking",
            "data": "EvkBCg1yZWRhY3RlZF9kYXRh",
        },
        {
            "type": "text",
            "text": "Final answer.",
        },
    ]


def test_anthropic_chat_session_unanswered_tool_use_synthesizes_tool_result():
    backend = AnthropicBackend(use_stateful_api=False)
    session = backend.create_chat(
        model="claude-3-5-sonnet-20241022",
        tools=[{"name": "read_file", "parameters": {}}],
    )

    events_turn1 = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_pending_1",
                "name": "read_file",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"filepath": "foo.py"}',
            },
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_stop"},
    ]
    mock_resp1 = io.BytesIO(
        b"".join([f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events_turn1])
    )
    with patch.object(backend, "_make_request", return_value=mock_resp1):
        list(session.send_message_stream("Read foo.py"))

    # User cancels tool execution and sends a plain prompt instead.
    mock_resp2 = io.BytesIO(b'data: {"type": "message_stop"}\n\n')
    with patch.object(backend, "_make_request", return_value=mock_resp2) as mock_req2:
        list(session.send_message_stream("Cancel that, do something else"))
        messages = mock_req2.call_args[1]["data"]["messages"]

        assert len(messages) == 3
        assert messages[1]["role"] == "assistant"
        assert messages[2]["role"] == "user"
        assert messages[2]["content"] == [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_pending_1",
                "content": "Tool call not executed.",
                "is_error": True,
            },
            {
                "type": "text",
                "text": "Cancel that, do something else",
            },
        ]


def test_anthropic_chat_session_role_dict_inputs_preserve_invariants():
    backend = AnthropicBackend(use_stateful_api=False)
    session = backend.create_chat(
        model="claude-3-5-sonnet-20241022",
        tools=[{"name": "read_file", "parameters": {}}],
    )

    # Seed an assistant turn with an unanswered tool_use block
    session.messages = [
        {"role": "user", "content": "Read foo.py"},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_pending_role",
                    "name": "read_file",
                    "input": {"filepath": "foo.py"},
                }
            ],
        },
    ]

    # Sending a list with a ToolResponse and a raw {"role": "user", ...} dict
    # merges them into a single user message rather than creating consecutive user turns.
    mock_resp = io.BytesIO(b'data: {"type": "message_stop"}\n\n')
    with patch.object(backend, "_make_request", return_value=mock_resp) as mock_req:
        list(
            session.send_message_stream(
                [
                    ToolResponse(
                        name="read_file",
                        response="contents",
                        call_id="toolu_pending_role",
                    ),
                    {"role": "user", "content": "Now summarize it."},
                ]
            )
        )
        messages = mock_req.call_args[1]["data"]["messages"]
        assert len(messages) == 3
        assert messages[2]["role"] == "user"
        assert messages[2]["content"] == [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_pending_role",
                "content": "contents",
            },
            {"type": "text", "text": "Now summarize it."},
        ]


def test_anthropic_chat_session_tool_response_without_call_id():
    backend = AnthropicBackend(use_stateful_api=False)
    session = backend.create_chat(model="claude-3-5-sonnet-20241022")

    # Turn 1: assistant emits tool_use with id 'toolu_hist_99'
    events_turn1 = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_hist_99",
                "name": "read_file",
                "input": {"filepath": "a.py"},
            },
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_stop"},
    ]
    mock_resp1 = io.BytesIO(
        b"".join([f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events_turn1])
    )
    with patch.object(backend, "_make_request", return_value=mock_resp1):
        list(session.send_message_stream("Read a.py"))

    # Turn 2: ToolResponse with call_id=None falls back to pending id in history
    mock_resp2 = io.BytesIO(b'data: {"type": "message_stop"}\n\n')
    with patch.object(backend, "_make_request", return_value=mock_resp2) as mock_req2:
        list(
            session.send_message_stream(
                ToolResponse(name="read_file", response="ok", call_id=None)
            )
        )
        messages = mock_req2.call_args[1]["data"]["messages"]
        assert messages[2]["content"] == [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_hist_99",
                "content": "ok",
            }
        ]

    # When no pending tool_use is in history, falls back to deterministic 'toolu_{i}'
    fresh_session = backend.create_chat(model="claude-3-5-sonnet-20241022")
    mock_resp3 = io.BytesIO(b'data: {"type": "message_stop"}\n\n')
    with patch.object(backend, "_make_request", return_value=mock_resp3) as mock_req3:
        list(
            fresh_session.send_message_stream(
                [
                    ToolResponse(name="t1", response="r1", call_id=None),
                    ToolResponse(name="t2", response="r2", call_id=None),
                ]
            )
        )
        messages = mock_req3.call_args[1]["data"]["messages"]
        assert messages[0]["content"] == [
            {"type": "tool_result", "tool_use_id": "toolu_0", "content": "r1"},
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "r2"},
        ]


def test_anthropic_chat_session_multiple_tool_calls():
    backend = AnthropicBackend(use_stateful_api=False)
    session = backend.create_chat(
        model="claude-3-5-sonnet-20241022",
        tools=[
            {"name": "read_file", "parameters": {}},
            {"name": "git_grep", "parameters": {}},
        ],
    )

    events_turn = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_a",
                "name": "read_file",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"filepath": "a.txt"}',
            },
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_b",
                "name": "git_grep",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"pattern": "TODO"}',
            },
        },
        {"type": "content_block_stop", "index": 1},
        {"type": "message_stop"},
    ]

    mock_resp = io.BytesIO(
        b"".join([f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events_turn])
    )

    with patch.object(backend, "_make_request", return_value=mock_resp):
        chunks = list(session.send_message_stream("Check both"))

        assert len(chunks) == 1
        assert len(chunks[0].tool_calls) == 2
        assert chunks[0].tool_calls[0].name == "read_file"
        assert chunks[0].tool_calls[1].name == "git_grep"

    # Multi-tool response in single user message
    resp_sse = io.BytesIO(
        b'data: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "All done"}}\n\ndata: {"type": "message_stop"}\n\n'
    )
    with patch.object(backend, "_make_request", return_value=resp_sse) as mock_req:
        list(
            session.send_message_stream(
                [
                    ToolResponse(
                        name="read_file", response="content_a", call_id="toolu_a"
                    ),
                    ToolResponse(
                        name="git_grep", response="content_b", call_id="toolu_b"
                    ),
                ]
            )
        )

        messages = mock_req.call_args[1]["data"]["messages"]
        user_msg = messages[2]
        assert user_msg["role"] == "user"
        assert len(user_msg["content"]) == 2
        assert user_msg["content"][0]["tool_use_id"] == "toolu_a"
        assert user_msg["content"][1]["tool_use_id"] == "toolu_b"


def test_anthropic_chat_session_consecutive_user_prompts_merged():
    backend = AnthropicBackend()
    session = backend.create_chat(model="claude-3-5-sonnet")

    resp1 = io.BytesIO(b'data: {"type": "message_stop"}\n\n')
    with patch.object(backend, "_make_request", return_value=resp1):
        list(session.send_message_stream("first message"))

    resp2 = io.BytesIO(b'data: {"type": "message_stop"}\n\n')
    with patch.object(backend, "_make_request", return_value=resp2) as mock_req:
        list(session.send_message_stream("second message"))

        messages = mock_req.call_args[1]["data"]["messages"]
        # Merged into single user turn
        assert len(messages) == 1
        assert messages[0]["content"] == "first message\n\nsecond message"


def test_get_backend_factory_resolves_anthropic_backend():
    config = {
        "active_backend": "Claude",
        "backends": {
            "Claude": {
                "api": "anthropic",
                "api_key_file": "~/.config/anthropic.token",
                "default_model": "claude-3-7-sonnet-20250219",
            }
        },
    }

    with patch(
        "vimini.common.backends.load_backend_api_key", return_value="fake-ant-key"
    ):
        backend = get_backend("Claude", config=config)
    assert isinstance(backend, AnthropicBackend)
    assert backend.base_url == "https://api.anthropic.com"
    assert backend.api_base_url == "https://api.anthropic.com/v1"
    assert backend.api_key == "fake-ant-key"


def test_anthropic_backend_missing_api_key_raises():
    config = {
        "active_backend": "Claude",
        "backends": {
            "Claude": {
                "api": "anthropic",
                "api_key_file": "~/.config/missing.token",
                "default_model": "claude-3-7-sonnet-20250219",
            }
        },
    }

    with patch("vimini.common.backends.load_backend_api_key", return_value=None):
        with pytest.raises(RuntimeError, match="API key for backend 'Claude'"):
            get_backend("Claude", config=config)


def test_anthropic_backend_keyless_allowed():
    config = {
        "active_backend": "LocalClaude",
        "backends": {
            "LocalClaude": {
                "api": "anthropic",
                "requires_api_key": False,
                "base_url": "http://localhost:8000/v1",
                "default_model": "claude-local",
            }
        },
    }

    backend = get_backend("LocalClaude", config=config)
    assert isinstance(backend, AnthropicBackend)
    assert backend.api_key is None
    assert backend.base_url == "http://localhost:8000"
    assert backend.api_base_url == "http://localhost:8000/v1"


# --- Phase 4: Anthropic Message Threads (Stateful Sessions & Fallback) Tests ---


def _encode_anthropic_sse(events):
    return io.BytesIO(
        b"".join(f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events)
    )


def test_anthropic_make_request_merges_beta_headers_without_mutating_config():
    backend = AnthropicBackend(
        base_url="https://api.anthropic.com",
        api_key="sk-ant-test",
        headers={"Anthropic-Beta": "interleaved-thinking-2025-05-14"},
    )

    mock_resp = MagicMock()
    mock_resp.read.return_value = b'{"status": "ok"}'

    with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
        backend._make_request(
            "/messages",
            data={"model": "claude-opus-5-5"},
            extra_headers={"anthropic-beta": ANTHROPIC_MESSAGE_THREADS_BETA},
        )
        req = mock_urlopen.call_args[0][0]
        assert (
            req.headers["Anthropic-beta"]
            == f"interleaved-thinking-2025-05-14,{ANTHROPIC_MESSAGE_THREADS_BETA}"
        )
        # Duplicate beta values are deduplicated and self.headers is untouched
        backend._make_request(
            "/messages",
            data={"model": "claude-opus-5-5"},
            extra_headers={
                "anthropic-beta": f"interleaved-thinking-2025-05-14,{ANTHROPIC_MESSAGE_THREADS_BETA}"
            },
        )
        req2 = mock_urlopen.call_args[0][0]
        assert (
            req2.headers["Anthropic-beta"]
            == f"interleaved-thinking-2025-05-14,{ANTHROPIC_MESSAGE_THREADS_BETA}"
        )

    assert backend.headers == {"Anthropic-Beta": "interleaved-thinking-2025-05-14"}


def test_anthropic_message_threads_multiturn_chaining_tools_and_usage():
    backend = AnthropicBackend(
        api_key="sk-ant-test",
        config={"max_tokens": 8192, "thinking_budget_tokens": 2048},
        use_stateful_api=True,
    )
    session = backend.create_chat(
        model="claude-opus-5-5",
        system_instruction="Be concise.",
        tools=[{"name": "read_file", "description": "Read", "parameters": {}}],
    )
    assert session.get_session_mode() == "stateful (threads)"

    # Turn 1: create thread -> thinking + text + tool_use + usage
    turn1_stream = _encode_anthropic_sse(
        [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "role": "assistant",
                    "usage": {
                        "input_tokens": 200,
                        "cache_creation_input_tokens": 300,
                        "output_tokens": 1,
                    },
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "Inspecting file..."},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig_1"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "Reading a.py."},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "read_file",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"filepath": "a.py"}',
                },
            },
            {"type": "content_block_stop", "index": 2},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 55},
            },
            {"type": "message_stop"},
        ]
    )

    # Turn 2: continue with tool_result delta
    turn2_stream = _encode_anthropic_sse(
        [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_2",
                    "role": "assistant",
                    "usage": {
                        "input_tokens": 50,
                        "cache_read_input_tokens": 520,
                        "output_tokens": 1,
                    },
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "File contains hello."},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 20},
            },
            {"type": "message_stop"},
        ]
    )

    # Turn 3: continue with follow-up user prompt delta
    turn3_stream = _encode_anthropic_sse(
        [
            {
                "type": "message_start",
                "message": {"id": "msg_3", "role": "assistant"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "You're welcome!"},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
            },
            {"type": "message_stop"},
        ]
    )

    recorded = []
    streams = iter([turn1_stream, turn2_stream, turn3_stream])

    def fake_make_request(endpoint, data=None, stream=False, extra_headers=None):
        recorded.append((endpoint, dict(data or {}), dict(extra_headers or {})))
        return next(streams)

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        chunks1 = list(session.send_message_stream("Read a.py"))
        chunks2 = list(
            session.send_message_stream(
                [ToolResponse(name="read_file", response="hello", call_id="toolu_1")]
            )
        )
        chunks3 = list(session.send_message_stream("Thanks"))

    # Verify Turn 1 chunks & create payload
    assert chunks1[0].thought == "Inspecting file..."
    assert chunks1[1].text == "Reading a.py."
    assert chunks1[2].tool_calls == [
        ToolCall(name="read_file", args={"filepath": "a.py"}, call_id="toolu_1")
    ]
    assert chunks1[2].usage == TokenUsage(
        input_tokens=500,
        output_tokens=55,
        cache_creation_tokens=300,
        total_tokens=555,
    )
    ep1, p1, h1 = recorded[0]
    assert ep1 == "/messages"
    assert h1 == {"anthropic-beta": ANTHROPIC_MESSAGE_THREADS_BETA}
    assert p1["thread"] == {"type": "create"}
    assert p1["system"] == "Be concise."
    assert p1["tools"][0]["name"] == "read_file"
    assert p1["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert p1["messages"] == [{"role": "user", "content": "Read a.py"}]

    # Verify Turn 2 sent ONLY tool_result delta, omitted system/tools, kept fixed fields
    assert chunks2[0].text == "File contains hello."
    assert chunks2[1].usage == TokenUsage(
        input_tokens=570,
        output_tokens=20,
        cache_read_tokens=520,
        total_tokens=590,
    )
    ep2, p2, h2 = recorded[1]
    assert ep2 == "/messages"
    assert h2 == {"anthropic-beta": ANTHROPIC_MESSAGE_THREADS_BETA}
    assert p2["thread"] == {"type": "continue", "previous_message_id": "msg_1"}
    assert "system" not in p2
    assert "tools" not in p2
    assert p2["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert p2["messages"] == [
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_1",
                    "content": "hello",
                }
            ],
        }
    ]

    # Verify Turn 3 sent ONLY new user message delta + previous_message_id="msg_2"
    assert chunks3[0].text == "You're welcome!"
    ep3, p3, h3 = recorded[2]
    assert ep3 == "/messages"
    assert h3 == {"anthropic-beta": ANTHROPIC_MESSAGE_THREADS_BETA}
    assert p3["thread"] == {"type": "continue", "previous_message_id": "msg_2"}
    assert "system" not in p3
    assert "tools" not in p3
    assert p3["messages"] == [{"role": "user", "content": "Thanks"}]

    # Local shadow history stays complete and accurate for telemetry & replay
    assert session.get_session_mode() == "stateful (threads)"
    stats = session.get_history_stats()
    assert stats["message_count"] == 6
    assert stats["role_counts"] == {"user": 3, "assistant": 3}


def test_anthropic_message_threads_turn1_unsupported_falls_back_and_sticks():
    backend = AnthropicBackend(api_key="sk-ant-test", use_stateful_api=True)
    session = backend.create_chat(
        model="claude-opus-5-5",
        system_instruction="Sys",
        tools=[{"name": "read_file", "parameters": {}}],
    )

    recorded = []

    def fake_make_request(endpoint, data=None, stream=False, extra_headers=None):
        recorded.append((dict(data or {}), dict(extra_headers or {})))
        if "thread" in (data or {}):
            raise RuntimeError(
                'Anthropic HTTP error 400: {"type": "error", "error": {"type": "invalid_request_error", "message": "HIPAA enabled", "details": {"error_code": "thread_unsupported_request", "unsupported": ["hipaa"]}}}'
            )
        return _encode_anthropic_sse(
            [
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "stateless reply"},
                },
                {"type": "message_stop"},
            ]
        )

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        c1 = list(session.send_message_stream("Hello"))
        c2 = list(session.send_message_stream("Follow up"))

        # New session on same backend skips threading immediately
        session2 = backend.create_chat(model="claude-opus-5-5")
        assert session2.get_session_mode() == "stateless"
        c3 = list(session2.send_message_stream("Hi again"))

    assert c1[0].text == "stateless reply"
    assert c2[0].text == "stateless reply"
    assert c3[0].text == "stateless reply"
    assert backend._supports_message_threads is False
    assert session.get_session_mode() == "stateless"

    # Only the very first request attempted thread: create
    assert len(recorded) == 4
    assert recorded[0][0]["thread"] == {"type": "create"}
    assert recorded[0][1] == {"anthropic-beta": ANTHROPIC_MESSAGE_THREADS_BETA}
    for payload, headers in recorded[1:]:
        assert "thread" not in payload
        assert headers == {}

    # User message was NOT duplicated on fallback
    assert recorded[1][0]["messages"] == [{"role": "user", "content": "Hello"}]
    assert recorded[1][0]["system"] == "Sys"


def test_anthropic_message_threads_auth_model_and_stateless_errors_do_not_disable():
    # 401 auth error must NOT disable message threads
    backend1 = AnthropicBackend(api_key="bad-key", use_stateful_api=True)
    session1 = backend1.create_chat(model="claude-opus-5-5")
    with (
        patch.object(
            backend1,
            "_make_request",
            side_effect=RuntimeError("Anthropic HTTP error 401: Unauthorized"),
        ),
        pytest.raises(RuntimeError, match="HTTP error 401"),
    ):
        list(session1.send_message_stream("Hi"))
    assert backend1._supports_message_threads is True
    assert session1.get_session_mode() == "stateful (threads)"

    # 404 model not found (no thread_not_found) must NOT disable or retry
    backend2 = AnthropicBackend(api_key="sk-ant-test", use_stateful_api=True)
    session2 = backend2.create_chat(model="nonexistent-model")
    with (
        patch.object(
            backend2,
            "_make_request",
            side_effect=RuntimeError(
                'Anthropic HTTP error 404: {"type": "error", "error": {"type": "not_found_error", "message": "model: nonexistent-model"}}'
            ),
        ) as mock_req2,
        pytest.raises(RuntimeError, match="HTTP error 404"),
    ):
        list(session2.send_message_stream("Hi"))
    assert mock_req2.call_count == 1
    assert backend2._supports_message_threads is True

    # 400 error that ALSO fails statelessly (e.g. bad max_tokens) must NOT disable threading
    backend3 = AnthropicBackend(api_key="sk-ant-test", use_stateful_api=True)
    session3 = backend3.create_chat(model="claude-opus-5-5")
    with (
        patch.object(
            backend3,
            "_make_request",
            side_effect=RuntimeError("Anthropic HTTP error 400: max_tokens too large"),
        ),
        pytest.raises(RuntimeError, match="max_tokens too large"),
    ):
        list(session3.send_message_stream("Hi"))
    assert backend3._supports_message_threads is True


def test_anthropic_message_threads_expired_replay_and_continue_unthreaded_degradation():
    backend = AnthropicBackend(api_key="sk-ant-test", use_stateful_api=True)
    session = backend.create_chat(
        model="claude-opus-5-5",
        system_instruction="Be concise.",
        tools=[{"name": "read_file", "parameters": {}}],
    )

    recorded = []
    turn_counter = {"n": 0}

    def fake_make_request(endpoint, data=None, stream=False, extra_headers=None):
        recorded.append((dict(data or {}), dict(extra_headers or {})))
        thread = (data or {}).get("thread")
        # Simulate expired thread on continue from msg_1, and also on continue from msg_2
        if isinstance(thread, dict) and thread.get("type") == "continue":
            raise RuntimeError(
                'Anthropic HTTP error 404: {"type": "error", "error": {"type": "not_found_error", "message": "Thread not found", "details": {"error_code": "thread_not_found"}}}'
            )
        turn_counter["n"] += 1
        n = turn_counter["n"]
        return _encode_anthropic_sse(
            [
                {"type": "message_start", "message": {"id": f"msg_{n}"}},
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": f"Reply {n}"},
                },
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                {"type": "message_stop"},
            ]
        )

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        # Turn 1: create -> msg_1
        c1 = list(session.send_message_stream("Turn 1"))
        assert c1[0].text == "Reply 1"
        assert session.get_session_mode() == "stateful (threads)"

        # Turn 2: continue(msg_1) gets 404 thread_not_found -> replays full shadow history in new create -> msg_2
        c2 = list(session.send_message_stream("Turn 2"))
        assert c2[0].text == "Reply 2"
        assert session.get_session_mode() == "stateful (threads)"
        assert session._last_message_id == "msg_2"

        # Turn 3: continue(msg_2) immediately after replay STILL gets 404 thread_not_found ->
        # degrades this session to stateless without disabling backend-wide support
        c3 = list(session.send_message_stream("Turn 3"))
        assert c3[0].text == "Reply 3"
        assert session.get_session_mode() == "stateless"
        assert backend._supports_message_threads is True

    # Call 0: Turn 1 create
    assert recorded[0][0]["thread"] == {"type": "create"}
    # Call 1: Turn 2 continue(msg_1) -> 404
    assert recorded[1][0]["thread"] == {
        "type": "continue",
        "previous_message_id": "msg_1",
    }
    # Call 2: Turn 2 replay create with full shadow history + system + tools
    assert recorded[2][0]["thread"] == {"type": "create"}
    assert recorded[2][0]["system"] == "Be concise."
    assert recorded[2][0]["tools"][0]["name"] == "read_file"
    assert recorded[2][0]["messages"] == [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": [{"type": "text", "text": "Reply 1"}]},
        {"role": "user", "content": "Turn 2"},
    ]
    # Call 3: Turn 3 continue(msg_2) -> 404
    assert recorded[3][0]["thread"] == {
        "type": "continue",
        "previous_message_id": "msg_2",
    }
    # Call 4: Turn 3 stateless fallback with full shadow history and no thread/beta header
    assert "thread" not in recorded[4][0]
    assert recorded[4][1] == {}
    assert recorded[4][0]["messages"] == [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": [{"type": "text", "text": "Reply 1"}]},
        {"role": "user", "content": "Turn 2"},
        {"role": "assistant", "content": [{"type": "text", "text": "Reply 2"}]},
        {"role": "user", "content": "Turn 3"},
    ]


def test_anthropic_message_threads_stream_error_refusal_and_fallback_reset():
    backend = AnthropicBackend(api_key="sk-ant-test", use_stateful_api=True)
    session = backend.create_chat(model="claude-opus-5-5", system_instruction="Sys")

    recorded = []

    turn1 = _encode_anthropic_sse(
        [
            {"type": "message_start", "message": {"id": "msg_good"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "OK"},
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
    )
    # Turn 2 errors mid-stream before message_stop: must NOT overwrite msg_good
    turn2_err = _encode_anthropic_sse(
        [
            {"type": "message_start", "message": {"id": "msg_broken"}},
            {
                "type": "error",
                "error": {"type": "overloaded_error", "message": "boom"},
            },
        ]
    )
    # Turn 3 gets refusal: must clear _last_message_id so Turn 4 starts a new create thread
    turn3_refusal = _encode_anthropic_sse(
        [
            {"type": "message_start", "message": {"id": "msg_refused"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Cannot do that."},
            },
            {"type": "message_delta", "delta": {"stop_reason": "refusal"}},
            {"type": "message_stop"},
        ]
    )
    # Turn 4 gets fallback_message in usage.iterations: must also clear _last_message_id
    turn4_fallback = _encode_anthropic_sse(
        [
            {"type": "message_start", "message": {"id": "msg_fb"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Fallback reply"},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {
                    "output_tokens": 5,
                    "iterations": [
                        {"type": "fallback_message", "model": "claude-sonnet-5-5"}
                    ],
                },
            },
            {"type": "message_stop"},
        ]
    )
    turn5_fresh = _encode_anthropic_sse(
        [
            {"type": "message_start", "message": {"id": "msg_fresh"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Fresh thread ok"},
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
    )

    streams = iter([turn1, turn2_err, turn3_refusal, turn4_fallback, turn5_fresh])

    def fake_make_request(endpoint, data=None, stream=False, extra_headers=None):
        recorded.append(dict(data or {}))
        return next(streams)

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        list(session.send_message_stream("Turn 1"))
        assert session._last_message_id == "msg_good"

        with pytest.raises(RuntimeError, match="boom"):
            list(session.send_message_stream("Turn 2"))
        # Stream error must not overwrite _last_message_id with msg_broken
        assert session._last_message_id == "msg_good"

        # Turn 3 triggers a new create because Turn 2 left a pending user message
        list(session.send_message_stream("Turn 3"))
        assert recorded[2]["thread"] == {"type": "create"}
        # Refusal clears _last_message_id
        assert session._last_message_id is None

        # Turn 4 starts a fresh create thread; fallback_message also clears _last_message_id
        list(session.send_message_stream("Turn 4"))
        assert recorded[3]["thread"] == {"type": "create"}
        assert recorded[3]["system"] == "Sys"
        assert session._last_message_id is None

        # Turn 5 starts a fresh create thread and establishes msg_fresh
        list(session.send_message_stream("Turn 5"))
        assert recorded[4]["thread"] == {"type": "create"}
        assert session._last_message_id == "msg_fresh"


def test_anthropic_message_threads_unanswered_tool_use_synthesizes_in_delta():
    backend = AnthropicBackend(api_key="sk-ant-test", use_stateful_api=True)
    session = backend.create_chat(
        model="claude-opus-5-5",
        tools=[{"name": "read_file", "parameters": {}}],
    )

    turn1 = _encode_anthropic_sse(
        [
            {"type": "message_start", "message": {"id": "msg_t1"}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_cancel_1",
                    "name": "read_file",
                    "input": {"filepath": "foo.py"},
                },
            },
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
            {"type": "message_stop"},
        ]
    )
    turn2 = _encode_anthropic_sse(
        [
            {"type": "message_start", "message": {"id": "msg_t2"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Cancelled."},
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
    )

    recorded = []
    streams = iter([turn1, turn2])

    def fake_make_request(endpoint, data=None, stream=False, extra_headers=None):
        recorded.append(dict(data or {}))
        return next(streams)

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        list(session.send_message_stream("Read foo.py"))
        list(session.send_message_stream("Cancel that"))

    assert recorded[1]["thread"] == {
        "type": "continue",
        "previous_message_id": "msg_t1",
    }
    assert recorded[1]["messages"] == [
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_cancel_1",
                    "content": "Tool call not executed.",
                    "is_error": True,
                },
                {"type": "text", "text": "Cancel that"},
            ],
        }
    ]


def test_anthropic_message_threads_continue_already_continued_replays():
    backend = AnthropicBackend(api_key="sk-ant-test", use_stateful_api=True)
    session = backend.create_chat(model="claude-opus-5-5", system_instruction="Sys")

    recorded = []

    def fake_make_request(endpoint, data=None, stream=False, extra_headers=None):
        recorded.append(dict(data or {}))
        thread = (data or {}).get("thread")
        if (
            isinstance(thread, dict)
            and thread.get("type") == "continue"
            and thread.get("previous_message_id") == "msg_1"
        ):
            raise RuntimeError(
                'Anthropic HTTP error 400: {"type": "error", "error": {"type": "invalid_request_error", "message": "already continued", "details": {"error_code": "thread_already_continued"}}}'
            )
        msg_id = "msg_1" if len(recorded) == 1 else "msg_2"
        return _encode_anthropic_sse(
            [
                {"type": "message_start", "message": {"id": msg_id}},
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": f"ok {msg_id}"},
                },
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                {"type": "message_stop"},
            ]
        )

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        c1 = list(session.send_message_stream("Turn 1"))
        c2 = list(session.send_message_stream("Turn 2"))

    assert c1[0].text == "ok msg_1"
    assert c2[0].text == "ok msg_2"
    assert session._last_message_id == "msg_2"
    assert recorded[2]["thread"] == {"type": "create"}
    assert recorded[2]["system"] == "Sys"
    assert len(recorded[2]["messages"]) == 3
