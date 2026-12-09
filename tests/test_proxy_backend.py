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
from vimini.common.backends.base import StreamChunk, TokenUsage, ToolCall, ToolResponse
from vimini.common.backends.proxy_backend import (
    ProxyBackend,
    ProxyChatSession,
    convert_schema_to_openai,
    convert_tools_to_openai,
    convert_tools_to_openai_responses,
)
from vimini.common.backends import get_backend


def test_convert_schema_to_openai():
    schema = types.Schema(
        type=types.Type.OBJECT,
        description="A test object",
        properties={
            "path": types.Schema(type=types.Type.STRING, description="File path"),
            "count": types.Schema(type=types.Type.INTEGER, enum=["1", "2"]),
            "items_list": types.Schema(
                type=types.Type.ARRAY,
                description="List of items",
                items=types.Schema(type=types.Type.STRING, description="Item"),
            ),
        },
        required=["path"],
    )

    converted = convert_schema_to_openai(schema)
    assert converted["type"] == "object"
    assert converted["description"] == "A test object"
    assert "path" in converted["properties"]
    assert converted["properties"]["path"]["type"] == "string"
    assert converted["properties"]["path"]["description"] == "File path"
    assert converted["properties"]["count"]["type"] == "integer"
    assert converted["properties"]["count"]["enum"] == ["1", "2"]
    assert converted["properties"]["items_list"]["type"] == "array"
    assert converted["properties"]["items_list"]["items"]["type"] == "string"
    assert converted["required"] == ["path"]


def test_convert_schema_none_and_dict():
    assert convert_schema_to_openai(None) == {"type": "object", "properties": {}}

    dict_schema = {"type": "STRING", "description": "test"}
    conv = convert_schema_to_openai(dict_schema)
    assert conv["type"] == "string"
    assert conv["description"] == "test"


def test_convert_tools_to_openai():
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

    openai_tools = convert_tools_to_openai([genai_tool])
    assert len(openai_tools) == 1
    assert openai_tools[0]["type"] == "function"
    fn = openai_tools[0]["function"]
    assert fn["name"] == "read_file"
    assert fn["description"] == "Reads file"
    assert fn["parameters"]["type"] == "object"
    assert "filepath" in fn["parameters"]["properties"]


def test_convert_tools_dict():
    dict_tool = {
        "type": "function",
        "function": {"name": "test_cmd", "parameters": {}},
    }
    tools = convert_tools_to_openai([dict_tool])
    assert len(tools) == 1
    assert tools[0]["function"]["name"] == "test_cmd"


def test_proxy_backend_init():
    backend = ProxyBackend(
        config={
            "base_url": "https://custom.api/v1/",
            "headers": {"X-Test": "123"},
        },
        api_key="my-key",
    )
    assert backend.base_url == "https://custom.api"
    assert backend.api_version == "v1"
    assert backend.api_base_url == "https://custom.api/v1"
    assert backend.api_key == "my-key"
    assert backend.headers == {"X-Test": "123"}


def test_proxy_backend_make_request_headers():
    backend = ProxyBackend(
        base_url="https://api.openai.com/v1",
        api_key="secret",
        headers={"X-Custom": "val"},
    )

    mock_resp = MagicMock()
    mock_resp.read.return_value = b'{"status": "ok"}'

    with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
        res = backend._make_request("/test", data={"hello": "world"})
        assert res == {"status": "ok"}

        req = mock_urlopen.call_args[0][0]
        assert req.full_url == "https://api.openai.com/v1/test"
        assert req.headers["Authorization"] == "Bearer secret"
        assert req.headers["X-custom"] == "val"
        assert req.headers["Content-type"] == "application/json"


def test_proxy_backend_make_request_error():
    backend = ProxyBackend()
    with patch(
        "urllib.request.urlopen",
        side_effect=HTTPError(
            "url", 401, "Unauthorized", {}, io.BytesIO(b"Invalid API Key")
        ),
    ):
        with pytest.raises(
            RuntimeError, match="ProxyAPI HTTP error 401: Invalid API Key"
        ):
            backend._make_request("/test")


def test_proxy_backend_list_models():
    backend = ProxyBackend()
    mock_data = {
        "object": "list",
        "data": [
            {"id": "gpt-4o", "name": "GPT-4o", "description": "Smart model"},
            {"id": "o3-mini"},
        ],
    }

    with patch.object(backend, "_make_request", return_value=mock_data):
        models = backend.list_models()
        assert len(models) == 2
        assert models[0]["name"] == "gpt-4o"
        assert models[0]["display_name"] == "GPT-4o"
        assert models[0]["description"] == "Smart model"
        assert models[0]["supported_actions"] == ["generateContent"]

        assert models[1]["name"] == "o3-mini"
        assert models[1]["display_name"] == "o3-mini"


def test_proxy_backend_generate_content():
    backend = ProxyBackend()
    mock_resp_data = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "This is generated content.",
                }
            }
        ]
    }

    with patch.object(backend, "_make_request", return_value=mock_resp_data):
        text = backend.generate_content(
            "Hello", model="gpt-4o", system_instruction="Be brief"
        )
        assert text == "This is generated content."


def test_proxy_backend_generate_content_stream():
    backend = ProxyBackend()

    sse_lines = [
        b'data: {"choices": [{"delta": {"reasoning_content": "Thinking..."}}]}\n\n',
        b'data: {"choices": [{"delta": {"content": "Hello"}}]}\n\n',
        b'data: {"choices": [{"delta": {"content": " World"}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    mock_resp = io.BytesIO(b"".join(sse_lines))

    with patch.object(backend, "_make_request", return_value=mock_resp):
        chunks = list(backend.generate_content_stream("Hi", model="gpt-4o"))

        assert len(chunks) == 3
        assert chunks[0].thought == "Thinking..."
        assert chunks[1].text == "Hello"
        assert chunks[2].text == " World"


def test_proxy_backend_generate_content_stream_list_prompt():
    backend = ProxyBackend()
    mock_resp = io.BytesIO(
        b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\ndata: [DONE]\n\n'
    )

    with patch.object(backend, "_make_request", return_value=mock_resp) as mock_req:
        chunks = list(
            backend.generate_content_stream(["part 1", "part 2", ""], model="gpt-4o")
        )
        assert len(chunks) == 1
        assert chunks[0].text == "ok"
        payload = mock_req.call_args[1]["data"]
        messages = payload["messages"]
        assert len(messages) == 1
        assert messages[0]["content"] == "part 1\n\npart 2"


def test_proxy_backend_generate_content_list_prompt():
    backend = ProxyBackend()
    mock_resp_data = {
        "choices": [{"message": {"role": "assistant", "content": "result"}}]
    }

    with patch.object(
        backend, "_make_request", return_value=mock_resp_data
    ) as mock_req:
        res = backend.generate_content(["line 1", "line 2"], model="gpt-4o")
        assert res == "result"
        payload = mock_req.call_args[1]["data"]
        messages = payload["messages"]
        assert len(messages) == 1
        assert messages[0]["content"] == "line 1\n\nline 2"


def test_proxy_backend_read_sse_stream_multiline_events_and_trailing_data():
    backend = ProxyBackend()
    stream = io.BytesIO(
        b': comment ignored\ndata: {"first":\ndata: true}\n\ndata: {"second": true}'
    )

    events = list(backend._read_sse_stream(stream))

    assert events == [{"first": True}, {"second": True}]


def test_proxy_backend_read_sse_stream_stops_on_done_event():
    backend = ProxyBackend()
    stream = io.BytesIO(
        b'data: {"first": true}\n\ndata: [DONE]\n\ndata: {"ignored": true}\n\n'
    )

    events = list(backend._read_sse_stream(stream))

    assert events == [{"first": True}]


def test_proxy_chat_session_streaming_and_tools():
    backend = ProxyBackend(use_stateful_api=False)
    session = backend.create_chat(
        model="gpt-4o",
        system_instruction="System prompt",
        tools=[{"name": "read_file", "parameters": {}}],
    )

    assert isinstance(session, ProxyChatSession)
    assert session.has_history() is False
    assert session.get_history() == []

    chunk_text = {"choices": [{"delta": {"content": "Let me read the file."}}]}
    chunk_tc1 = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"file',
                            },
                        }
                    ]
                }
            }
        ]
    }
    chunk_tc2 = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"arguments": 'path": "test.py"}'},
                        }
                    ]
                }
            }
        ]
    }

    sse_lines = [
        f"data: {json.dumps(chunk_text)}\n\n".encode("utf-8"),
        f"data: {json.dumps(chunk_tc1)}\n\n".encode("utf-8"),
        f"data: {json.dumps(chunk_tc2)}\n\n".encode("utf-8"),
        b"data: [DONE]\n\n",
    ]
    mock_resp = io.BytesIO(b"".join(sse_lines))

    with patch.object(backend, "_make_request", return_value=mock_resp):
        chunks = list(session.send_message_stream("Check file"))

        # Should yield text chunk first, then tool_calls chunk at stream end
        assert len(chunks) == 2
        assert chunks[0].text == "Let me read the file."
        assert len(chunks[1].tool_calls) == 1
        tc = chunks[1].tool_calls[0]
        assert tc.name == "read_file"
        assert tc.args == {"filepath": "test.py"}
        assert tc.call_id == "call_1"

    # Now verify tool response turn
    resp_sse_lines = [
        b'data: {"choices": [{"delta": {"content": "File content processed."}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    mock_resp2 = io.BytesIO(b"".join(resp_sse_lines))

    tool_res = ToolResponse(
        name="read_file", response="file content here", call_id="call_1"
    )
    with patch.object(backend, "_make_request", return_value=mock_resp2) as mock_req:
        chunks2 = list(session.send_message_stream([tool_res]))
        assert len(chunks2) == 1
        assert chunks2[0].text == "File content processed."

        # Verify messages sent to API in second turn
        call_payload = mock_req.call_args[1]["data"]
        messages = call_payload["messages"]
        # Messages should contain: system, user, assistant (with tool_calls), tool response
        assert len(messages) == 4
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        assert messages[2]["role"] == "assistant"
        assert messages[2]["tool_calls"][0]["function"]["name"] == "read_file"
        assert messages[3]["role"] == "tool"
        assert messages[3]["tool_call_id"] == "call_1"
        assert messages[3]["content"] == "file content here"


def test_proxy_chat_session_preserves_provider_tool_metadata():
    backend = ProxyBackend(use_stateful_api=False)
    session = backend.create_chat(
        model="gemini-via-openai-proxy",
        tools=[{"name": "git_grep", "parameters": {}}],
    )

    first_turn = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_sig",
                                "type": "function",
                                "function": {
                                    "name": "git_grep",
                                    "arguments": '{"pattern":"PROXY-API.md"}',
                                    "thought_signature": "opaque-gemini-signature",
                                },
                                "provider_extra": "keep-me",
                            }
                        ]
                    }
                }
            ]
        }
    ]
    first_resp = io.BytesIO(
        b"".join(
            [f"data: {json.dumps(chunk)}\n\n".encode("utf-8") for chunk in first_turn]
            + [b"data: [DONE]\n\n"]
        )
    )

    with patch.object(backend, "_make_request", return_value=first_resp):
        chunks = list(session.send_message_stream("Find the docs"))

    assert len(chunks) == 1
    assert chunks[0].tool_calls == [
        ToolCall(
            name="git_grep",
            args={"pattern": "PROXY-API.md"},
            call_id="call_sig",
        )
    ]

    second_resp = io.BytesIO(
        b'data: {"choices": [{"delta": {"content": "done"}}]}\n\ndata: [DONE]\n\n'
    )
    tool_response = ToolResponse(
        name="git_grep",
        response={"result": "matches"},
        call_id="call_sig",
    )
    with patch.object(backend, "_make_request", return_value=second_resp) as mock_req:
        list(session.send_message_stream([tool_response]))

    messages = mock_req.call_args[1]["data"]["messages"]
    assistant_tool_call = messages[1]["tool_calls"][0]
    assert assistant_tool_call["provider_extra"] == "keep-me"
    assert (
        assistant_tool_call["function"]["thought_signature"]
        == "opaque-gemini-signature"
    )


def test_proxy_chat_session_preserves_metadata_for_sparse_tool_call_index():
    backend = ProxyBackend(use_stateful_api=False)
    session = backend.create_chat(
        model="gemini-via-openai-proxy",
        tools=[{"name": "git_grep", "parameters": {}}],
    )

    first_turn = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 2,
                                "id": "call_sparse",
                                "type": "function",
                                "function": {
                                    "name": "git_grep",
                                    "arguments": '{"pattern":"sparse"}',
                                    "thought_signature": "sparse-signature",
                                },
                                "provider_extra": "sparse-extra",
                            }
                        ]
                    }
                }
            ]
        }
    ]
    first_resp = io.BytesIO(
        b"".join(
            [f"data: {json.dumps(chunk)}\n\n".encode("utf-8") for chunk in first_turn]
            + [b"data: [DONE]\n\n"]
        )
    )

    with patch.object(backend, "_make_request", return_value=first_resp):
        chunks = list(session.send_message_stream("Find sparse metadata"))

    assert chunks == [
        StreamChunk(
            tool_calls=[
                ToolCall(
                    name="git_grep",
                    args={"pattern": "sparse"},
                    call_id="call_sparse",
                )
            ]
        )
    ]

    second_resp = io.BytesIO(
        b'data: {"choices": [{"delta": {"content": "done"}}]}\n\ndata: [DONE]\n\n'
    )
    tool_response = ToolResponse(
        name="git_grep",
        response={"result": "matches"},
        call_id="call_sparse",
    )
    with patch.object(backend, "_make_request", return_value=second_resp) as mock_req:
        list(session.send_message_stream([tool_response]))

    messages = mock_req.call_args[1]["data"]["messages"]
    assistant_tool_call = messages[1]["tool_calls"][0]
    assert assistant_tool_call["id"] == "call_sparse"
    assert assistant_tool_call["provider_extra"] == "sparse-extra"
    assert assistant_tool_call["function"]["thought_signature"] == "sparse-signature"


def test_proxy_chat_session_deduplicates_repeated_tool_call_name():
    backend = ProxyBackend(use_stateful_api=False)
    session = backend.create_chat(
        model="openai-compatible-model",
        tools=[{"name": "read_file", "parameters": {}}],
    )

    first_turn = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_repeat",
                                "function": {
                                    "name": "read_file",
                                    "arguments": '{"filepath":"a.py"}',
                                },
                            }
                        ]
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"name": "read_file"},
                            }
                        ]
                    }
                }
            ]
        },
    ]
    first_resp = io.BytesIO(
        b"".join(
            [f"data: {json.dumps(chunk)}\n\n".encode("utf-8") for chunk in first_turn]
            + [b"data: [DONE]\n\n"]
        )
    )

    with patch.object(backend, "_make_request", return_value=first_resp):
        chunks = list(session.send_message_stream("Read the file"))

    assert chunks == [
        StreamChunk(
            tool_calls=[
                ToolCall(
                    name="read_file",
                    args={"filepath": "a.py"},
                    call_id="call_repeat",
                )
            ]
        )
    ]

    second_resp = io.BytesIO(
        b'data: {"choices": [{"delta": {"content": "done"}}]}\n\ndata: [DONE]\n\n'
    )
    tool_response = ToolResponse(
        name="read_file",
        response="contents",
        call_id="call_repeat",
    )
    with patch.object(backend, "_make_request", return_value=second_resp) as mock_req:
        list(session.send_message_stream([tool_response]))

    messages = mock_req.call_args[1]["data"]["messages"]
    assistant_tool_call = messages[1]["tool_calls"][0]
    assert assistant_tool_call["function"]["name"] == "read_file"


def test_merge_streamed_function_name_preserves_chunked_names():
    merge = ProxyChatSession._merge_streamed_function_name

    name = merge("", "read")
    assert name == "read"
    assert merge(name, "") == "read"
    name = merge(name, "_file")
    assert name == "read_file"

    # Character-by-character streaming preserves repeated characters across boundaries
    chars = list("apply_patch")
    char_merged = ""
    for c in chars:
        char_merged = merge(char_merged, c)
    assert char_merged == "apply_patch"

    assert merge("ap", "p") == "app"
    assert merge("get_git_com", "m") == "get_git_comm"
    assert merge("edit", "text") == "edittext"

    # Repeated complete names should not be appended.
    assert merge("read_file", "read_file") == "read_file"


def test_get_backend_factory_resolves_proxy_backend():
    config = {
        "active_backend": "Custom 1",
        "backends": {
            "Custom 1": {
                "api": "openai",
                "base_url": "https://api.proxy.com/v1",
                "api_key_file": "~/.config/proxyapi.token",
                "default_model": "gpt-4o",
            }
        },
    }

    with patch("vimini.common.backends.load_backend_api_key", return_value="fake-key"):
        backend = get_backend("Custom 1", config=config)
    assert isinstance(backend, ProxyBackend)
    assert backend.base_url == "https://api.proxy.com"
    assert backend.api_base_url == "https://api.proxy.com/v1"


# --- Phase 2: OpenAI Responses API (Stateful Sessions & Fallback) Tests ---


def _encode_sse_events(events):
    parts = []
    for ev in events:
        if isinstance(ev, tuple):
            ev_name, payload = ev
            parts.append(
                f"event: {ev_name}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
            )
        else:
            parts.append(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
    return io.BytesIO(b"".join(parts))


def test_convert_tools_to_openai_responses():
    genai_tool = types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="read_file",
                description="Reads a file",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"filepath": types.Schema(type=types.Type.STRING)},
                    required=["filepath"],
                ),
            )
        ]
    )
    nested_dict = {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "Lists files",
            "parameters": {"type": "object", "properties": {}},
        },
    }

    converted = convert_tools_to_openai_responses([genai_tool, nested_dict])
    assert len(converted) == 2
    assert converted[0] == {
        "type": "function",
        "name": "read_file",
        "description": "Reads a file",
        "parameters": {
            "type": "object",
            "properties": {"filepath": {"type": "string"}},
            "required": ["filepath"],
        },
        "strict": False,
    }
    assert converted[1] == {
        "type": "function",
        "name": "list_dir",
        "description": "Lists files",
        "parameters": {"type": "object", "properties": {}},
        "strict": False,
    }


def test_proxy_responses_api_multiturn_chaining_tools_and_usage():
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=True)
    session = backend.create_chat(
        model="gpt-5",
        system_instruction="Be concise.",
        tools=[{"name": "read_file", "description": "Read", "parameters": {}}],
    )
    assert session.get_session_mode() == "stateful (responses)"

    # Turn 1: reasoning + text + streamed function call + usage
    turn1_stream = _encode_sse_events(
        [
            {"type": "response.created", "response": {"id": "resp_1"}},
            {
                "type": "response.reasoning_summary_text.delta",
                "delta": "Inspecting file...",
            },
            ("response.output_text.delta", {"delta": "Let me read it."}),
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "fc_item_1",
                    "type": "function_call",
                    "call_id": "call_abc",
                    "name": "read_file",
                    "arguments": "",
                },
            },
            {
                "type": "response.function_call_arguments.delta",
                "output_index": 0,
                "item_id": "fc_item_1",
                "delta": '{"filepath":',
            },
            {
                "type": "response.function_call_arguments.delta",
                "output_index": 0,
                "item_id": "fc_item_1",
                "delta": ' "a.py"}',
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "fc_item_1",
                    "type": "function_call",
                    "call_id": "call_abc",
                    "name": "read_file",
                    "arguments": '{"filepath": "a.py"}',
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": 90,
                        "total_tokens": 590,
                        "input_tokens_details": {"cached_tokens": 100},
                        "output_tokens_details": {"reasoning_tokens": 40},
                    },
                },
            },
        ]
    )

    # Turn 2: tool output delta -> final answer
    turn2_stream = _encode_sse_events(
        [
            {"type": "response.created", "response": {"id": "resp_2"}},
            {"type": "response.output_text.delta", "delta": "File contains hello."},
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_2",
                    "usage": {
                        "input_tokens": 620,
                        "output_tokens": 25,
                        "total_tokens": 645,
                        "input_tokens_details": {"cached_tokens": 480},
                    },
                },
            },
        ]
    )

    # Turn 3: follow-up user prompt delta
    turn3_stream = _encode_sse_events(
        [
            {"type": "response.created", "response": {"id": "resp_3"}},
            {"type": "response.output_text.delta", "delta": "Done!"},
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_3",
                    "usage": {"input_tokens": 700, "output_tokens": 10},
                },
            },
        ]
    )

    recorded = []
    streams = iter([turn1_stream, turn2_stream, turn3_stream])

    def fake_make_request(endpoint, data=None, stream=False):
        recorded.append((endpoint, dict(data or {})))
        return next(streams)

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        chunks1 = list(session.send_message_stream("Read a.py"))
        chunks2 = list(
            session.send_message_stream(
                [ToolResponse(name="read_file", response="hello", call_id="call_abc")]
            )
        )
        chunks3 = list(session.send_message_stream("Thanks"))

    # Verify Turn 1 chunks & payload
    assert chunks1[0].thought == "Inspecting file..."
    assert chunks1[1].text == "Let me read it."
    assert chunks1[2].tool_calls == [
        ToolCall(name="read_file", args={"filepath": "a.py"}, call_id="call_abc")
    ]
    assert chunks1[2].usage == TokenUsage(
        input_tokens=500,
        output_tokens=90,
        thought_tokens=40,
        cache_read_tokens=100,
        total_tokens=590,
    )
    ep1, p1 = recorded[0]
    assert ep1 == "/responses"
    assert p1["instructions"] == "Be concise."
    assert p1["store"] is True
    assert p1["stream"] is True
    assert "previous_response_id" not in p1
    assert p1["input"] == [{"role": "user", "content": "Read a.py"}]
    assert p1["tools"][0]["type"] == "function"
    assert p1["tools"][0]["name"] == "read_file"

    # Verify Turn 2 sent ONLY the function_call_output delta + previous_response_id
    assert chunks2[0].text == "File contains hello."
    assert chunks2[1].usage == TokenUsage(
        input_tokens=620,
        output_tokens=25,
        cache_read_tokens=480,
        total_tokens=645,
    )
    ep2, p2 = recorded[1]
    assert ep2 == "/responses"
    assert p2["previous_response_id"] == "resp_1"
    assert p2["input"] == [
        {"type": "function_call_output", "call_id": "call_abc", "output": "hello"}
    ]

    # Verify Turn 3 sent ONLY the new user prompt delta + previous_response_id
    assert chunks3[0].text == "Done!"
    ep3, p3 = recorded[2]
    assert ep3 == "/responses"
    assert p3["previous_response_id"] == "resp_2"
    assert p3["input"] == [{"role": "user", "content": "Thanks"}]

    # Shadow history stats remain accurate
    assert session.get_session_mode() == "stateful (responses)"
    stats = session.get_history_stats()
    assert stats["message_count"] == 6
    assert stats["role_counts"] == {"user": 2, "assistant": 3, "tool": 1}


def test_proxy_responses_api_turn1_404_falls_back_and_sticks():
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=True)
    session = backend.create_chat(model="local-model", system_instruction="Sys")

    endpoints_called = []
    chat_payloads = []

    def fake_make_request(endpoint, data=None, stream=False):
        endpoints_called.append(endpoint)
        if endpoint == "/responses":
            raise RuntimeError("ProxyAPI HTTP error 404: Not Found")
        chat_payloads.append(dict(data or {}))
        return io.BytesIO(
            b'data: {"choices": [{"delta": {"content": "stateless reply"}}]}\n\n'
            b"data: [DONE]\n\n"
        )

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        chunks1 = list(session.send_message_stream("Hello"))
        chunks2 = list(session.send_message_stream("Follow up"))

        # New session on the same backend should skip /responses immediately
        session2 = backend.create_chat(model="local-model")
        assert session2.get_session_mode() == "stateless"
        chunks3 = list(session2.send_message_stream("Hi again"))

    assert chunks1[0].text == "stateless reply"
    assert chunks2[0].text == "stateless reply"
    assert chunks3[0].text == "stateless reply"
    assert backend._supports_responses_api is False
    assert session.get_session_mode() == "stateless"

    # /responses was probed only once
    assert endpoints_called == [
        "/responses",
        "/chat/completions",
        "/chat/completions",
        "/chat/completions",
    ]
    # User message was NOT duplicated on fallback
    assert chat_payloads[0]["messages"] == [
        {"role": "system", "content": "Sys"},
        {"role": "user", "content": "Hello"},
    ]


def test_proxy_responses_api_auth_error_does_not_disable_stateful_support():
    backend = ProxyBackend(api_key="bad-key", use_stateful_api=True)
    session = backend.create_chat(model="gpt-5")

    with (
        patch.object(
            backend,
            "_make_request",
            side_effect=RuntimeError("ProxyAPI HTTP error 401: Unauthorized"),
        ),
        pytest.raises(RuntimeError, match="HTTP error 401"),
    ):
        list(session.send_message_stream("Hello"))

    assert backend._supports_responses_api is True
    assert session.get_session_mode() == "stateful (responses)"


def test_proxy_responses_api_expired_previous_response_id_recovers_with_shadow_history():
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=True)
    session = backend.create_chat(model="gpt-5", system_instruction="Sys")

    turn1_stream = _encode_sse_events(
        [
            {"type": "response.output_text.delta", "delta": "First reply"},
            {"type": "response.completed", "response": {"id": "resp_expired"}},
        ]
    )
    fallback_stream = io.BytesIO(
        b'data: {"choices": [{"delta": {"content": "Recovered reply"}}]}\n\n'
        b"data: [DONE]\n\n"
    )

    recorded = []

    def fake_make_request(endpoint, data=None, stream=False):
        recorded.append((endpoint, dict(data or {})))
        if endpoint == "/responses" and "previous_response_id" not in (data or {}):
            return turn1_stream
        if (
            endpoint == "/responses"
            and data.get("previous_response_id") == "resp_expired"
        ):
            raise RuntimeError(
                "ProxyAPI HTTP error 400: previous_response_id 'resp_expired' not found"
            )
        return fallback_stream

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        c1 = list(session.send_message_stream("Turn 1"))
        c2 = list(session.send_message_stream("Turn 2"))

    assert c1[0].text == "First reply"
    assert c2[0].text == "Recovered reply"
    assert session.get_session_mode() == "stateless"
    # Backend capability remains True for other/future sessions
    assert backend._supports_responses_api is True

    # Fallback call replayed full shadow history without duplicating Turn 2
    ep_fallback, payload_fallback = recorded[2]
    assert ep_fallback == "/chat/completions"
    assert payload_fallback["messages"] == [
        {"role": "system", "content": "Sys"},
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "First reply"},
        {"role": "user", "content": "Turn 2"},
    ]


def test_proxy_responses_api_failed_event_preserves_last_response_id():
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=True)
    session = backend.create_chat(model="gpt-5")

    turn1_stream = _encode_sse_events(
        [
            {"type": "response.output_text.delta", "delta": "OK"},
            {"type": "response.completed", "response": {"id": "resp_good"}},
        ]
    )
    turn2_failed_stream = _encode_sse_events(
        [
            {"type": "response.created", "response": {"id": "resp_bad"}},
            {
                "type": "response.failed",
                "response": {"error": {"message": "server exploded"}},
            },
        ]
    )

    streams = iter([turn1_stream, turn2_failed_stream])
    with patch.object(
        backend, "_make_request", side_effect=lambda *a, **kw: next(streams)
    ):
        list(session.send_message_stream("Turn 1"))
        assert session._last_response_id == "resp_good"
        with pytest.raises(RuntimeError, match="server exploded"):
            list(session.send_message_stream("Turn 2"))

    # Failed response ID must NOT overwrite the last valid completed ID
    assert session._last_response_id == "resp_good"


def test_proxy_responses_api_stops_immediately_on_response_completed():
    """
    OpenAI /v1/responses does not emit [DONE]; the session must break out of
    the SSE stream on response.completed and close the socket without waiting
    for EOF on keep-alive HTTP connections.
    """
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=True)
    session = backend.create_chat(model="gpt-5")

    closed = {"flag": False}

    class KeepAliveStream:
        def __init__(self):
            self._lines = iter(
                [
                    b"event: response.output_text.delta\n",
                    b'data: {"type": "response.output_text.delta", "delta": "Hi"}\n',
                    b"\n",
                    b"event: response.completed\n",
                    b'data: {"type": "response.completed", "response": {"id": "resp_ka", "usage": {"input_tokens": 10, "output_tokens": 2}}}\n',
                    b"\n",
                ]
            )

        def __iter__(self):
            return self

        def __next__(self):
            try:
                return next(self._lines)
            except StopIteration:
                raise AssertionError(
                    "Stream reader must not wait for EOF after response.completed"
                )

        def close(self):
            closed["flag"] = True

    with patch.object(backend, "_make_request", return_value=KeepAliveStream()):
        chunks = list(session.send_message_stream("Hello"))

    assert closed["flag"] is True
    assert chunks[0].text == "Hi"
    assert chunks[1].usage == TokenUsage(
        input_tokens=10, output_tokens=2, total_tokens=12
    )
    assert session._last_response_id == "resp_ka"


def test_convert_tools_to_openai_responses_preserves_empty_object_properties():
    from vimini.common.backends.base import FunctionDeclaration, Schema, Tool, Type

    tool = Tool(
        function_declarations=[
            FunctionDeclaration(name="build_code", parameters=Schema(type=Type.OBJECT)),
            FunctionDeclaration(
                name="fix_format",
                parameters=Schema(type=Type.OBJECT, properties={}),
            ),
        ]
    )
    converted = convert_tools_to_openai_responses([tool])
    assert converted[0]["parameters"] == {"type": "object", "properties": {}}
    assert converted[1]["parameters"] == {"type": "object", "properties": {}}


def test_proxy_responses_api_empty_non_responses_stream_falls_back():
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=True)
    session = backend.create_chat(model="proxy-model")

    def fake_make_request(endpoint, data=None, stream=False):
        if endpoint == "/responses":
            return io.BytesIO(b'{"unexpected": true}')
        return io.BytesIO(
            b'data: {"choices": [{"delta": {"content": "fallback ok"}}]}\n\n'
            b"data: [DONE]\n\n"
        )

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        chunks = list(session.send_message_stream("Hi"))

    assert chunks[0].text == "fallback ok"
    assert session.get_session_mode() == "stateless"
    assert backend._supports_responses_api is False


def test_proxy_responses_api_ignores_empty_tool_name_and_backfills_from_completed():
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=True)
    session = backend.create_chat(model="gpt-5")

    stream = _encode_sse_events(
        [
            {"type": "response.created", "response": {"id": "resp_bf"}},
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"id": "fc_item_1", "type": "function_call"},
            },
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {"id": "fc_item_empty", "type": "function_call"},
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_bf",
                    "output": [
                        {
                            "id": "fc_item_1",
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "read_file",
                            "arguments": '{"filepath": "README.md"}',
                        }
                    ],
                },
            },
        ]
    )
    with patch.object(backend, "_make_request", return_value=stream):
        chunks = list(session.send_message_stream("Read README.md"))
    assert chunks[0].tool_calls == [
        ToolCall(name="read_file", args={"filepath": "README.md"}, call_id="call_1")
    ]


def test_proxy_responses_api_preserves_args_on_mismatched_index_empty_done_and_dict_args():
    """
    Regression tests for Responses API function call argument edge cases:
    - Mismatched output_index between output_item.added and arguments.delta (matched via item_id)
    - Placeholder arguments='{}' in output_item.added followed by deltas
    - Empty arguments='' in .done events must not erase streamed arguments
    - Dict-typed arguments in Responses-compatible proxies
    """
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=True)
    session = backend.create_chat(model="gpt-5")

    stream = _encode_sse_events(
        [
            {"type": "response.created", "response": {"id": "resp_edge"}},
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "id": "fc_item_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "read_file",
                    "arguments": "{}",
                },
            },
            {
                "type": "response.function_call_arguments.delta",
                "output_index": 0,
                "item_id": "fc_item_1",
                "delta": '{"filepath":',
            },
            {
                "type": "response.function_call_arguments.delta",
                "output_index": 0,
                "item_id": "fc_item_1",
                "delta": ' "README.md"}',
            },
            {
                "type": "response.function_call_arguments.done",
                "output_index": 0,
                "item_id": "fc_item_1",
                "arguments": "",
            },
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "id": "fc_item_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "read_file",
                    "arguments": "",
                },
            },
            {
                "type": "response.output_item.done",
                "output_index": 2,
                "item": {
                    "id": "fc_item_2",
                    "type": "function_call",
                    "call_id": "call_2",
                    "name": "git_grep",
                    "arguments": {"pattern": "create_chat"},
                },
            },
            {
                "type": "response.completed",
                "response": {"id": "resp_edge"},
            },
        ]
    )

    with patch.object(backend, "_make_request", return_value=stream):
        chunks = list(session.send_message_stream("Inspect files"))

    assert chunks[0].tool_calls == [
        ToolCall(name="read_file", args={"filepath": "README.md"}, call_id="call_1"),
        ToolCall(name="git_grep", args={"pattern": "create_chat"}, call_id="call_2"),
    ]


def test_convert_tools_to_openai_responses_sets_strict_false_for_agent_tools():
    from vimini.agent.chat import get_agent_tools

    converted = convert_tools_to_openai_responses(get_agent_tools())
    assert len(converted) > 0
    for tool in converted:
        assert tool["type"] == "function"
        assert tool["strict"] is False
        assert tool["parameters"]["type"] == "object"
        assert "properties" in tool["parameters"]

    # Explicit strict=True is preserved
    explicit = convert_tools_to_openai_responses(
        [
            {
                "type": "function",
                "function": {"name": "f", "strict": True, "parameters": {}},
            }
        ]
    )
    assert explicit[0]["strict"] is True
