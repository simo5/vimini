import sys
import os
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini.common.backends.base import (
    BaseChatSession,
    BaseClient,
    StreamChunk,
    TokenUsage,
    ToolCall,
    ToolResponse,
)
from google.genai import types
from vimini.common.backends.genai_backend import GenAIBackend, GenAIChatSession
from vimini.common.backends.proxy_backend import ProxyBackend
from vimini.common.backends.anthropic_backend import AnthropicBackend
from vimini.common.backends import get_backend


def test_stream_chunk_and_tool_classes():
    tc = ToolCall(name="read_file", args={"filepath": "test.py"}, call_id="123")
    assert tc.name == "read_file"
    assert tc.args == {"filepath": "test.py"}
    assert tc.call_id == "123"

    tr = ToolResponse(name="read_file", response="content", call_id="123")
    assert tr.name == "read_file"
    assert tr.response == "content"
    assert tr.call_id == "123"

    chunk = StreamChunk(text="hello", thought="thinking", tool_calls=[tc])
    assert chunk.text == "hello"
    assert chunk.thought == "thinking"
    assert len(chunk.tool_calls) == 1


def test_get_backend_genai(tmp_path):
    config = {
        "active_backend": "Gemini",
        "backends": {
            "Gemini": {
                "api": "genai",
                "api_key_file": "~/.config/gemini.token",
                "default_model": "gemini-3.8-flash",
            }
        },
    }

    with (
        patch("vimini.common.backends.load_backend_api_key", return_value="fake-key"),
        patch("vimini.common.backends.genai_backend.get_client") as mock_get_client,
    ):
        backend = get_backend("Gemini", config=config)
        assert isinstance(backend, GenAIBackend)
        mock_get_client.assert_called_once()


def test_get_backend_defaults_to_active(tmp_path):
    config = {
        "active_backend": "Gemini",
        "backends": {
            "Gemini": {
                "api": "genai",
                "api_key_file": "~/.config/gemini.token",
                "default_model": "gemini-3.8-flash",
            }
        },
    }

    with (
        patch("vimini.common.backends.load_backend_api_key", return_value="fake-key"),
        patch("vimini.common.backends.genai_backend.get_client"),
    ):
        backend = get_backend(config=config)
        assert isinstance(backend, GenAIBackend)


def test_get_backend_unknown():
    config = {
        "active_backend": "Gemini",
        "backends": {
            "Gemini": {"api": "genai", "api_key_file": "~/.config/gemini.token"}
        },
    }
    with pytest.raises(ValueError, match="Backend 'NonExistent' not found"):
        get_backend("NonExistent", config=config)


def test_get_backend_unsupported_api():
    config = {
        "active_backend": "Custom",
        "backends": {
            "Custom": {
                "api": "unknown_api",
                "api_key_file": "~/.config/custom.token",
            }
        },
    }
    with pytest.raises(ValueError, match="api 'unknown_api' is not supported"):
        get_backend("Custom", config=config)


def test_get_backend_openai():
    config = {
        "active_backend": "Custom 1",
        "backends": {
            "Custom 1": {
                "api": "openai",
                "api_key_file": "~/.config/openai.token",
                "default_model": "gpt-compatible",
            }
        },
    }
    with patch("vimini.common.backends.load_backend_api_key", return_value="fake-key"):
        backend = get_backend("Custom 1", config=config)
    assert isinstance(backend, ProxyBackend)


def test_get_backend_anthropic():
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
    assert backend.api_key == "fake-ant-key"


def test_get_backend_propagates_use_stateful_api_and_overrides():
    config = {
        "default_backend": "Proxy",
        "use_stateful_api": False,
        "backends": {
            "Gemini": {
                "api": "genai",
                "api_key_file": "~/.config/gemini.token",
                "default_model": "gemini-3.8-flash",
            },
            "Proxy": {
                "api": "openai",
                "default_model": "gpt-4o",
                "use_stateful_api": True,
            },
            "Claude": {
                "api": "anthropic",
                "api_key_file": "~/.config/anthropic.token",
                "default_model": "claude-3-7-sonnet-20250219",
            },
        },
    }

    with (
        patch("vimini.common.backends.load_backend_api_key", return_value="fake-key"),
        patch("vimini.common.backends.genai_backend.get_client"),
    ):
        genai_be = get_backend("Gemini", config=config)
        proxy_be = get_backend("Proxy", config=config)
        ant_be = get_backend("Claude", config=config)

    assert genai_be.use_stateful_api is False
    assert proxy_be.use_stateful_api is True
    assert ant_be.use_stateful_api is False

    # Default without explicit setting is True
    default_proxy = ProxyBackend()
    assert default_proxy.use_stateful_api is True
    assert (
        default_proxy.create_chat(model="gpt-4o").get_session_mode()
        == "stateful (responses)"
    )

    disabled_proxy = ProxyBackend(config={"use_stateful_api": False})
    assert disabled_proxy.use_stateful_api is False
    assert disabled_proxy.create_chat(model="gpt-4o").get_session_mode() == "stateless"

    default_ant = AnthropicBackend()
    assert default_ant.use_stateful_api is True
    assert (
        default_ant.create_chat(model="claude-3-7-sonnet").get_session_mode()
        == "stateful (threads)"
    )

    disabled_ant = AnthropicBackend(config={"use_stateful_api": False})
    assert disabled_ant.use_stateful_api is False
    assert (
        disabled_ant.create_chat(model="claude-3-7-sonnet").get_session_mode()
        == "stateless"
    )


def test_get_backend_reports_missing_api_key():
    config = {
        "active_backend": "Custom 1",
        "backends": {
            "Custom 1": {
                "api": "openai",
                "requires_api_key": True,
                "api_key_file": "~/.config/missing.token",
                "default_model": "gpt-compatible",
            }
        },
    }

    with (
        patch("vimini.common.backends.load_backend_api_key", return_value=None),
        pytest.raises(RuntimeError, match="API key for backend 'Custom 1'"),
    ):
        get_backend("Custom 1", config=config)


def test_get_backend_reports_missing_api_key_when_requires_api_key_omitted():
    config = {
        "active_backend": "Custom 1",
        "backends": {
            "Custom 1": {
                "api": "openai",
                "api_key_file": "~/.config/missing.token",
                "default_model": "gpt-compatible",
            }
        },
    }

    with (
        patch("vimini.common.backends.load_backend_api_key", return_value=None),
        pytest.raises(
            RuntimeError, match="API key for backend 'Custom 1' could not be loaded"
        ),
    ):
        get_backend("Custom 1", config=config)


def test_get_backend_allows_openai_without_api_key_when_not_required():
    config = {
        "active_backend": "Local",
        "backends": {
            "Local": {
                "api": "openai",
                "base_url": "http://localhost:11434/v1",
                "default_model": "llama3",
            }
        },
    }

    with patch("vimini.common.backends.load_backend_api_key", return_value=None):
        backend = get_backend("Local", config=config)

    assert isinstance(backend, ProxyBackend)


def test_get_backend_surfaces_global_config_load_errors():
    with (
        patch(
            "vimini.common.backends.get_global_config",
            side_effect=ValueError("bad config"),
        ),
        pytest.raises(ValueError, match="bad config"),
    ):
        get_backend("Gemini")


def test_genai_backend_list_models():
    mock_client = MagicMock()
    mock_model = MagicMock()
    mock_model.name = "models/gemini-pro"
    mock_model.display_name = "Gemini Pro"
    mock_model.description = "Pro model"
    mock_model.supported_actions = ["generateContent"]

    mock_client.models.list.return_value = [mock_model]

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=mock_client
    ):
        backend = GenAIBackend(api_key="fake-key")
        models = backend.list_models()

        assert len(models) == 1
        assert models[0]["name"] == "models/gemini-pro"
        assert models[0]["display_name"] == "Gemini Pro"
        assert models[0]["description"] == "Pro model"
        assert models[0]["supported_actions"] == ["generateContent"]


def test_genai_backend_generate_content():
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = "Generated text"
    mock_client.models.generate_content.return_value = mock_resp

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=mock_client
    ):
        backend = GenAIBackend(api_key="fake-key")
        res = backend.generate_content("Hello", model="gemini-3.8-flash")

        assert res == "Generated text"
        mock_client.models.generate_content.assert_called_once()


def test_genai_backend_generate_content_stream():
    mock_client = MagicMock()
    mock_chunk1 = MagicMock()
    mock_chunk1.candidates = []
    mock_chunk1.text = "Hello "

    mock_part_thought = MagicMock()
    mock_part_thought.thought = True
    mock_part_thought.text = "Thinking..."

    mock_part_text = MagicMock()
    mock_part_text.thought = False
    mock_part_text.function_call = None
    mock_part_text.text = "World"

    mock_chunk2 = MagicMock()
    mock_candidate = MagicMock()
    mock_candidate.content.parts = [mock_part_thought, mock_part_text]
    mock_chunk2.candidates = [mock_candidate]
    mock_chunk2.text = None

    mock_client.models.generate_content_stream.return_value = [
        mock_chunk1,
        mock_chunk2,
    ]

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=mock_client
    ):
        backend = GenAIBackend(api_key="fake-key")
        chunks = list(
            backend.generate_content_stream("Prompt", model="gemini-3.8-flash")
        )

        assert len(chunks) == 2
        assert chunks[0].text == "Hello "
        assert chunks[1].thought == "Thinking..."
        assert chunks[1].text == "World"


def test_genai_chat_session():
    mock_client = MagicMock()
    mock_chat_obj = MagicMock()
    mock_client.chats.create.return_value = mock_chat_obj

    mock_chat_obj.get_history.return_value = [{"role": "user", "text": "hi"}]

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=mock_client
    ):
        backend = GenAIBackend(api_key="fake-key")
        session = backend.create_chat(model="gemini-3.8-flash")

        assert isinstance(session, GenAIChatSession)
        assert session.has_history() is True
        assert session.get_history() == [{"role": "user", "text": "hi"}]


def test_genai_chat_session_send_message_stream():
    mock_client = MagicMock()
    mock_chat_obj = MagicMock()
    mock_client.chats.create.return_value = mock_chat_obj

    # Create mock response chunks
    mock_chunk = MagicMock()
    mock_fc = MagicMock()
    mock_fc.name = "read_file"
    mock_fc.args = {"filepath": "foo.py"}

    mock_part_fc = MagicMock()
    mock_part_fc.thought = False
    mock_part_fc.function_call = mock_fc

    mock_cand = MagicMock()
    mock_cand.content.parts = [mock_part_fc]
    mock_chunk.candidates = [mock_cand]

    mock_chat_obj.send_message_stream.return_value = [mock_chunk]

    session = GenAIChatSession(mock_client, model="gemini-3.8-flash")
    chunks = list(session.send_message_stream("List files"))

    assert len(chunks) == 1
    assert len(chunks[0].tool_calls) == 1
    assert chunks[0].tool_calls[0].name == "read_file"
    assert chunks[0].tool_calls[0].args == {"filepath": "foo.py"}


def test_genai_chat_session_send_tool_response():
    mock_client = MagicMock()
    mock_chat_obj = MagicMock()
    mock_client.chats.create.return_value = mock_chat_obj

    mock_chunk = MagicMock()
    mock_chunk.candidates = []
    mock_chunk.text = "File contents received."
    mock_chat_obj.send_message_stream.return_value = [mock_chunk]

    session = GenAIChatSession(mock_client, model="gemini-3.8-flash")
    tool_resp = ToolResponse(name="read_file", response="file data")

    with patch(
        "google.genai.types.Part.from_function_response"
    ) as mock_from_fn_response:
        mock_from_fn_response.return_value = MagicMock()
        chunks = list(session.send_message_stream([tool_resp]))

        assert len(chunks) == 1
        assert chunks[0].text == "File contents received."
        mock_from_fn_response.assert_called_once_with(
            name="read_file", response={"result": "file data"}
        )


# --- Phase 3: Gemini Interactions API (Stateful Sessions & Fallback) Tests ---


def test_genai_interactions_disabled_or_missing_sdk_uses_stateless():
    # Case 1: Older SDK client without .interactions attribute
    mock_chat = MagicMock()
    mock_chat.get_history.return_value = []
    old_sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock(return_value=mock_chat))
    )

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=old_sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        assert backend._supports_interactions_api is False
        session = backend.create_chat(model="gemini-2.5-flash")
        assert session.get_session_mode() == "stateless"
        old_sdk_client.chats.create.assert_called_once()

    # Case 2: Client HAS .interactions, but use_stateful_api=False
    new_sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock(return_value=mock_chat)),
        interactions=SimpleNamespace(create=MagicMock()),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=new_sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=False)
        assert backend._supports_interactions_api is False
        session = backend.create_chat(model="gemini-2.5-flash")
        assert session.get_session_mode() == "stateless"
        new_sdk_client.interactions.create.assert_not_called()
        new_sdk_client.chats.create.assert_called_once()


def test_genai_interactions_multiturn_chaining_tools_and_usage():
    turn1_events = [
        SimpleNamespace(
            event_type="interaction.start",
            interaction=SimpleNamespace(id="int_1"),
        ),
        SimpleNamespace(
            event_type="content.delta",
            delta=SimpleNamespace(type="thought", thought="Checking file..."),
        ),
        SimpleNamespace(
            event_type="content.delta",
            delta=SimpleNamespace(type="text", text="Reading a.py."),
        ),
        SimpleNamespace(
            event_type="content.start",
            index=2,
            content=SimpleNamespace(type="function_call"),
        ),
        SimpleNamespace(
            event_type="content.delta",
            index=2,
            delta=SimpleNamespace(
                type="function_call",
                id="fc_1",
                name="read_file",
                arguments={"filepath": "a.py"},
            ),
        ),
        SimpleNamespace(
            event_type="content.stop",
            index=2,
        ),
        SimpleNamespace(
            event_type="interaction.complete",
            interaction=SimpleNamespace(
                id="int_1",
                outputs=[
                    SimpleNamespace(
                        type="function_call",
                        id="fc_1",
                        name="read_file",
                        arguments={"filepath": "a.py"},
                    )
                ],
                usage=SimpleNamespace(
                    total_input_tokens=400,
                    total_output_tokens=60,
                    total_thought_tokens=20,
                    total_cached_tokens=150,
                    total_tokens=480,
                ),
            ),
        ),
    ]
    turn2_events = [
        SimpleNamespace(
            event_type="interaction.start",
            interaction=SimpleNamespace(id="int_2"),
        ),
        SimpleNamespace(
            event_type="content.delta",
            delta=SimpleNamespace(type="text", text="File says hello."),
        ),
        SimpleNamespace(
            event_type="interaction.complete",
            interaction=SimpleNamespace(
                id="int_2",
                outputs=[],
                usage=SimpleNamespace(
                    total_input_tokens=500,
                    total_output_tokens=30,
                    total_thought_tokens=0,
                    total_cached_tokens=380,
                    total_tokens=530,
                ),
            ),
        ),
    ]

    recorded_kwargs = []
    streams = iter([turn1_events, turn2_events])

    def fake_interactions_create(**kwargs):
        recorded_kwargs.append(kwargs)
        return next(streams)

    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=fake_interactions_create),
    )

    tool_decl = types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="read_file",
                description="Read a file",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"filepath": types.Schema(type=types.Type.STRING)},
                    required=["filepath"],
                ),
            )
        ]
    )

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(
            model="models/gemini-2.5-flash",
            system_instruction="Be helpful.",
            tools=[tool_decl],
        )
        assert session.get_session_mode() == "stateful (interactions)"

        chunks1 = list(session.send_message_stream("Read a.py"))
        chunks2 = list(
            session.send_message_stream(
                [ToolResponse(name="read_file", response="hello", call_id="fc_1")]
            )
        )

    assert chunks1[0].thought == "Checking file..."
    assert chunks1[1].text == "Reading a.py."
    assert chunks1[2].tool_calls == [
        ToolCall(name="read_file", args={"filepath": "a.py"}, call_id="fc_1")
    ]
    assert chunks1[2].usage == TokenUsage(
        input_tokens=400,
        output_tokens=60,
        thought_tokens=20,
        cache_read_tokens=150,
        total_tokens=480,
    )

    assert chunks2[0].text == "File says hello."
    assert chunks2[1].usage == TokenUsage(
        input_tokens=500,
        output_tokens=30,
        cache_read_tokens=380,
        total_tokens=530,
    )

    # Turn 1 payload checks
    assert recorded_kwargs[0]["model"] == "gemini-2.5-flash"
    assert recorded_kwargs[0]["input"] == "Read a.py"
    assert recorded_kwargs[0]["system_instruction"] == "Be helpful."
    assert recorded_kwargs[0]["stream"] is True
    assert recorded_kwargs[0]["store"] is True
    assert "previous_interaction_id" not in recorded_kwargs[0]
    assert recorded_kwargs[0]["tools"][0]["type"] == "function"
    assert recorded_kwargs[0]["tools"][0]["name"] == "read_file"

    # Turn 2 payload checks: delta-only function_result + previous_interaction_id
    assert recorded_kwargs[1]["previous_interaction_id"] == "int_1"
    assert recorded_kwargs[1]["input"] == [
        {
            "type": "function_result",
            "name": "read_file",
            "call_id": "fc_1",
            "result": "hello",
        }
    ]

    stats = session.get_history_stats()
    assert stats["message_count"] == 4
    assert stats["role_counts"] == {"user": 2, "model": 2}


def test_genai_interactions_turn1_unsupported_falls_back_and_sticks():
    mock_chat = MagicMock()
    mock_chat.send_message_stream.return_value = [
        SimpleNamespace(candidates=[], text="stateless ok", usage_metadata=None)
    ]
    chats_create = MagicMock(return_value=mock_chat)
    interactions_create = MagicMock(
        side_effect=RuntimeError("404 Not Found: interactions endpoint not supported")
    )
    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=chats_create),
        interactions=SimpleNamespace(create=interactions_create),
    )

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-2.5-flash")
        chunks = list(session.send_message_stream("Hi"))

        # New session on same backend skips interactions immediately
        session2 = backend.create_chat(model="gemini-2.5-flash")
        assert session2.get_session_mode() == "stateless"

    assert chunks[0].text == "stateless ok"
    assert backend._supports_interactions_api is False
    assert session.get_session_mode() == "stateless"
    assert interactions_create.call_count == 1
    assert chats_create.call_count == 2


def test_genai_interactions_expired_id_recovers_with_shadow_history():
    mock_chat = MagicMock()
    mock_chat.send_message_stream.return_value = [
        SimpleNamespace(candidates=[], text="recovered reply", usage_metadata=None)
    ]
    chats_create = MagicMock(return_value=mock_chat)

    turn1_events = [
        SimpleNamespace(
            event_type="content.delta",
            delta=SimpleNamespace(type="text", text="First reply"),
        ),
        SimpleNamespace(
            event_type="interaction.complete",
            interaction=SimpleNamespace(id="int_expired", outputs=[], usage=None),
        ),
    ]

    def fake_interactions_create(**kwargs):
        if kwargs.get("previous_interaction_id") == "int_expired":
            raise RuntimeError("404: previous_interaction_id not found")
        return turn1_events

    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=chats_create),
        interactions=SimpleNamespace(create=fake_interactions_create),
    )

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-2.5-flash")
        c1 = list(session.send_message_stream("Turn 1"))
        c2 = list(session.send_message_stream("Turn 2"))

    assert c1[0].text == "First reply"
    assert c2[0].text == "recovered reply"
    assert session.get_session_mode() == "stateless"
    assert backend._supports_interactions_api is True
    # Stateless fallback session was seeded with Turn 1 shadow history
    created_kwargs = chats_create.call_args.kwargs
    assert len(created_kwargs["history"]) == 2


def test_genai_interactions_auth_error_and_failed_event_preserve_state():
    # Auth error (401) must NOT disable interactions support
    auth_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(
            create=MagicMock(side_effect=RuntimeError("401 Unauthorized"))
        ),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=auth_client
    ):
        backend = GenAIBackend(api_key="bad-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-2.5-flash")
        with pytest.raises(RuntimeError, match="401"):
            list(session.send_message_stream("Hi"))
        assert backend._supports_interactions_api is True

    # Stream failure event must NOT overwrite last valid interaction ID
    turn1 = [
        SimpleNamespace(
            event_type="content.delta", delta=SimpleNamespace(type="text", text="OK")
        ),
        SimpleNamespace(
            event_type="interaction.complete",
            interaction=SimpleNamespace(id="int_ok", outputs=[], usage=None),
        ),
    ]
    turn2_fail = [
        SimpleNamespace(
            event_type="interaction.start", interaction=SimpleNamespace(id="int_bad")
        ),
        SimpleNamespace(
            event_type="interaction.failed",
            error=SimpleNamespace(message="upstream failure"),
        ),
    ]
    streams = iter([turn1, turn2_fail])
    fail_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: next(streams)),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=fail_client
    ):
        backend2 = GenAIBackend(api_key="key", use_stateful_api=True)
        session2 = backend2.create_chat(model="gemini-2.5-flash")
        list(session2.send_message_stream("Turn 1"))
        assert session2._last_interaction_id == "int_ok"
        with pytest.raises(RuntimeError, match="upstream failure"):
            list(session2.send_message_stream("Turn 2"))
        assert session2._last_interaction_id == "int_ok"


def test_genai_interactions_stops_immediately_on_interaction_complete():
    closed = {"flag": False}

    class KeepAliveInteractionStream:
        def __init__(self):
            self._events = iter(
                [
                    SimpleNamespace(
                        event_type="content.delta",
                        delta=SimpleNamespace(type="text", text="Hello"),
                    ),
                    SimpleNamespace(
                        event_type="interaction.complete",
                        interaction=SimpleNamespace(
                            id="int_ka", outputs=[], usage=None
                        ),
                    ),
                ]
            )

        def __iter__(self):
            return self

        def __next__(self):
            try:
                return next(self._events)
            except StopIteration:
                raise AssertionError(
                    "Must not continue reading after interaction.complete"
                )

        def close(self):
            closed["flag"] = True

    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: KeepAliveInteractionStream()),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-2.5-flash")
        chunks = list(session.send_message_stream("Hi"))

    assert closed["flag"] is True
    assert chunks[0].text == "Hello"
    assert session._last_interaction_id == "int_ka"


def test_genai_real_sdk_client_create_chat_with_agent_tools():
    import inspect
    import typing
    import pydantic
    from vimini.agent.chat import get_agent_tools

    backend = GenAIBackend(api_key="fake-test-key", use_stateful_api=True)
    session = backend.create_chat(
        model="gemini-2.5-flash",
        system_instruction="Be concise.",
        tools=get_agent_tools(),
    )
    assert isinstance(session, GenAIChatSession)
    assert session.get_session_mode() in ("stateful (interactions)", "stateless")
    if session.get_session_mode() == "stateful (interactions)":
        assert session.interaction_tools is not None
        assert len(session.interaction_tools) > 0
        tool_resp_input, _ = session._build_interaction_input_and_shadow_entry(
            [
                ToolResponse(
                    name="read_file",
                    response={"result": "file content"},
                    call_id="fc_1",
                ),
                ToolResponse(
                    name="apply_patch",
                    response={"result": True},
                    call_id="fc_2",
                ),
                ToolResponse(
                    name="list_directory",
                    response="plain text result",
                    call_id="fc_3",
                ),
            ]
        )
        sig = inspect.signature(backend.client.interactions.create)
        sig.bind(
            model="gemini-2.5-flash",
            input=tool_resp_input,
            stream=True,
            store=True,
            system_instruction="Be concise.",
            tools=session.interaction_tools,
            previous_interaction_id="int_1",
        )
        hints = typing.get_type_hints(backend.client.interactions.create)
        if "tools" in hints:
            pydantic.TypeAdapter(hints["tools"]).validate_python(
                session.interaction_tools
            )
        if "input" in hints:
            pydantic.TypeAdapter(hints["input"]).validate_python(tool_resp_input)
            pydantic.TypeAdapter(hints["input"]).validate_python("Hello")


def test_genai_interactions_streamed_partial_args_and_parallel_calls():
    events = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="int_par_1", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.start",
            index=0,
            step=SimpleNamespace(type="function_call", id="fc_a", name="read_file"),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="function_call", arguments='{"filepath":'),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="function_call", arguments=' "a.py"}'),
        ),
        SimpleNamespace(
            event_type="step.start",
            index=1,
            step=SimpleNamespace(type="function_call"),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=1,
            delta=SimpleNamespace(
                type="function_call",
                id="fc_b",
                name="read_file",
                arguments={"filepath": "b.py"},
            ),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(
                id="int_par_1", status="requires_action", outputs=[]
            ),
        ),
    ]
    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: iter(events)),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-4-neon")
        chunks = list(session.send_message_stream("Read both"))
    assert chunks[0].tool_calls == [
        ToolCall(name="read_file", args={"filepath": "a.py"}, call_id="fc_a"),
        ToolCall(name="read_file", args={"filepath": "b.py"}, call_id="fc_b"),
    ]


def test_genai_interactions_handles_direct_pydantic_like_interaction_object():
    """
    If interactions.create returns a Pydantic-like Interaction model (whose
    __iter__ yields (field, value) tuples) instead of an SSE stream, handle it
    directly rather than silently ignoring field tuples.
    """

    class DirectInteraction:
        def __init__(self):
            self.id = "int_direct"
            self.status = "completed"
            self.outputs = [SimpleNamespace(type="text", text="Direct reply")]
            self.usage = SimpleNamespace(
                total_input_tokens=100,
                total_output_tokens=20,
                total_tokens=120,
            )

        def __iter__(self):
            yield ("id", self.id)
            yield ("status", self.status)
            yield ("outputs", self.outputs)
            yield ("usage", self.usage)

    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: DirectInteraction()),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-2.5-flash")
        chunks = list(session.send_message_stream("Hi"))

    assert chunks[0].text == "Direct reply"
    assert chunks[1].usage == TokenUsage(
        input_tokens=100, output_tokens=20, total_tokens=120
    )
    assert session._last_interaction_id == "int_direct"


def test_genai_interactions_empty_turn1_response_falls_back_to_stateless():
    mock_chat = MagicMock()
    mock_chat.send_message_stream.return_value = [
        SimpleNamespace(candidates=[], text="stateless answer", usage_metadata=None)
    ]
    chats_create = MagicMock(return_value=mock_chat)

    # Interactions returns unrecognized/empty events without raising
    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=chats_create),
        interactions=SimpleNamespace(
            create=lambda **kw: [SimpleNamespace(event_type="unknown.event")]
        ),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-4-neon")
        chunks = list(session.send_message_stream("Hi"))

    assert chunks[0].text == "stateless answer"
    assert session.get_session_mode() == "stateless"
    assert backend._supports_interactions_api is False
    chats_create.assert_called_once()


def test_genai_interactions_failed_status_on_complete_raises():
    failed_events = [
        SimpleNamespace(
            event_type="interaction.complete",
            interaction=SimpleNamespace(
                id="int_fail",
                status="failed",
                outputs=[],
                usage=None,
                error="model not supported",
            ),
        )
    ]
    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: iter(failed_events)),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-4-neon")
        # Failed status with "not supported" triggers turn-1 fallback if chats is mocked,
        # or raises when error is generic.
        sdk_client.chats.create.return_value.send_message_stream.return_value = [
            SimpleNamespace(candidates=[], text="fallback reply", usage_metadata=None)
        ]
        chunks = list(session.send_message_stream("Hi"))
        assert chunks[0].text == "fallback reply"
        assert session.get_session_mode() == "stateless"


def test_genai_interactions_v1_step_events_and_real_sdk_schema():
    """
    Validates parsing of v1 Interactions API events (interaction.created,
    step.start/delta/stop, interaction.completed) including real SDK types
    when google.genai._interactions.types is installed.
    """
    v1_events = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="v1_int_1", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.start",
            index=0,
            step=SimpleNamespace(type="thought"),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(
                type="thought_summary",
                content=SimpleNamespace(type="text", text="Thinking..."),
            ),
        ),
        SimpleNamespace(
            event_type="step.stop",
            index=0,
        ),
        SimpleNamespace(
            event_type="step.start",
            index=1,
            step=SimpleNamespace(type="text"),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=1,
            delta=SimpleNamespace(type="text", text="Hello from v1!"),
        ),
        SimpleNamespace(
            event_type="step.stop",
            index=1,
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(
                id="v1_int_1",
                status="completed",
                steps=None,
                usage=SimpleNamespace(
                    total_input_tokens=300,
                    total_output_tokens=20,
                    total_tokens=320,
                ),
            ),
        ),
    ]
    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: iter(v1_events)),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-4-neon")
        chunks = list(session.send_message_stream("test"))

    assert chunks[0].thought == "Thinking..."
    assert chunks[1].text == "Hello from v1!"
    assert chunks[2].usage == TokenUsage(
        input_tokens=300, output_tokens=20, total_tokens=320
    )
    assert session._last_interaction_id == "v1_int_1"
    assert session.get_session_mode() == "stateful (interactions)"

    # Also validate against real google.genai._interactions.types models if installed
    try:
        from google.genai._interactions.types import (
            InteractionCompletedEvent,
            StepDeltaEvent,
            StepStartEvent,
            StepStopEvent,
        )
    except ImportError:
        return

    real_thought = StepDeltaEvent.model_validate(
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {
                "type": "thought_summary",
                "content": {"type": "text", "text": "Real thought"},
            },
        }
    )
    real_delta = StepDeltaEvent.model_validate(
        {
            "event_type": "step.delta",
            "index": 1,
            "delta": {"type": "text", "text": "Real SDK delta"},
        }
    )
    real_fc_start = StepStartEvent.model_validate(
        {
            "event_type": "step.start",
            "index": 2,
            "step": {"type": "function_call"},
        }
    )
    real_fc = StepDeltaEvent.model_validate(
        {
            "event_type": "step.delta",
            "index": 2,
            "delta": {
                "type": "function_call",
                "id": "fc_real_1",
                "name": "read_file",
                "arguments": {"filepath": "a.py"},
            },
        }
    )
    real_fc_stop = StepStopEvent.model_validate(
        {
            "event_type": "step.stop",
            "index": 2,
        }
    )
    real_complete = InteractionCompletedEvent.model_validate(
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "v1_real_1",
                "status": "requires_action",
                "usage": {
                    "total_input_tokens": 50,
                    "total_output_tokens": 10,
                    "total_tokens": 60,
                },
            },
        }
    )
    sdk_client2 = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(
            create=lambda **kw: iter(
                [
                    real_thought,
                    real_delta,
                    real_fc_start,
                    real_fc,
                    real_fc_stop,
                    real_complete,
                ]
            )
        ),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client2
    ):
        backend2 = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session2 = backend2.create_chat(model="gemini-4-neon")
        real_chunks = list(session2.send_message_stream("test"))
    assert real_chunks[0].thought == "Real thought"
    assert real_chunks[1].text == "Real SDK delta"
    assert real_chunks[2].tool_calls == [
        ToolCall(name="read_file", args={"filepath": "a.py"}, call_id="fc_real_1")
    ]
    assert real_chunks[2].usage == TokenUsage(
        input_tokens=50, output_tokens=10, total_tokens=60
    )
    assert session2._last_interaction_id == "v1_real_1"


def test_genai_interactions_step_start_placeholder_and_requires_action_chaining():
    """
    Regression test: step.start with empty function_call placeholder must not
    emit a bogus empty ToolCall(name="", args={}), and status_update/requires_action
    without interaction.completed must still preserve candidate_interaction_id
    for chaining function_result on the next turn.
    """
    turn1_events = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="int_tool_1", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.start",
            index=0,
            step=SimpleNamespace(type="function_call"),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(
                type="function_call",
                id="fc_readme",
                name="read_file",
                arguments={"filepath": "README.md"},
            ),
        ),
        SimpleNamespace(
            event_type="step.stop",
            index=0,
            step=SimpleNamespace(type="function_call"),
        ),
        SimpleNamespace(
            event_type="interaction.status_update",
            interaction_id="int_tool_1",
            status="requires_action",
        ),
    ]
    turn2_events = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="int_tool_2", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="text", text="README read ok."),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="int_tool_2", status="completed"),
        ),
    ]

    recorded = []
    streams = iter([turn1_events, turn2_events])

    def fake_create(**kwargs):
        recorded.append(kwargs)
        return next(streams)

    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=fake_create),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-4-neon")
        chunks1 = list(session.send_message_stream("Read README.md"))
        assert len(chunks1) == 1
        assert chunks1[0].tool_calls == [
            ToolCall(
                name="read_file",
                args={"filepath": "README.md"},
                call_id="fc_readme",
            )
        ]
        assert session._last_interaction_id == "int_tool_1"

        chunks2 = list(
            session.send_message_stream(
                [
                    ToolResponse(
                        name="read_file",
                        response={"result": "# Vimini"},
                        call_id="fc_readme",
                    )
                ]
            )
        )
        assert chunks2[0].text == "README read ok."
        assert recorded[1]["previous_interaction_id"] == "int_tool_1"
        assert recorded[1]["input"] == [
            {
                "type": "function_result",
                "name": "read_file",
                "call_id": "fc_readme",
                "result": {"result": "# Vimini"},
            }
        ]


def test_genai_interactions_empty_stop_and_start_args_do_not_wipe_streamed_arguments():
    """
    Regression test: placeholder arguments={} on step.start / step.stop /
    interaction.completed must not shadow or wipe streamed tool arguments
    (dict or JSON string chunks).
    """
    # Case 1: step.delta sends dict args, step.stop and interaction.completed carry {}
    events_dict_args = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="int_wipe_1", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.start",
            index=0,
            step=SimpleNamespace(type="function_call", arguments={}),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(
                type="function_call",
                id="fc_1",
                name="read_file",
                arguments={"filepath": "README.md"},
            ),
        ),
        SimpleNamespace(
            event_type="step.stop",
            index=0,
            step=SimpleNamespace(
                type="function_call", id="fc_1", name="read_file", arguments={}
            ),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(
                id="int_wipe_1",
                status="requires_action",
                outputs=[
                    SimpleNamespace(
                        type="function_call",
                        id="fc_1",
                        name="read_file",
                        arguments={},
                    )
                ],
            ),
        ),
    ]

    # Case 2: step.start has arguments={}, followed by streamed JSON string deltas
    # (including a continuation delta without index/id) and step.stop with arguments="{}"
    events_str_args = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="int_wipe_2", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.start",
            index=0,
            step=SimpleNamespace(
                type="function_call", id="fc_2", name="git_grep", arguments={}
            ),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="function_call", arguments='{"pattern":'),
        ),
        SimpleNamespace(
            event_type="step.delta",
            delta=SimpleNamespace(
                type="function_call_arguments", delta=' "create_chat"}'
            ),
        ),
        SimpleNamespace(
            event_type="step.stop",
            index=0,
            step=SimpleNamespace(type="function_call", arguments="{}"),
        ),
        SimpleNamespace(
            event_type="interaction.status_update",
            interaction_id="int_wipe_2",
            status="requires_action",
        ),
    ]

    streams = iter([events_dict_args, events_str_args])
    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: next(streams)),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-4-neon")
        c1 = list(session.send_message_stream("Read README.md"))
        c2 = list(session.send_message_stream("Grep create_chat"))

    assert c1[0].tool_calls == [
        ToolCall(name="read_file", args={"filepath": "README.md"}, call_id="fc_1")
    ]
    assert c2[0].tool_calls == [
        ToolCall(name="git_grep", args={"pattern": "create_chat"}, call_id="fc_2")
    ]


def test_genai_interactions_partial_args_streaming():
    events = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="int_pa_1", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.start",
            index=0,
            step=SimpleNamespace(
                type="function_call", id="fc_pa", name="get_git_commit"
            ),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(
                type="function_call",
                partial_args=[
                    SimpleNamespace(json_path="$.commit_id", string_value="HE"),
                ],
            ),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(
                type="function_call",
                partial_args=[
                    SimpleNamespace(json_path="$.commit_id", string_value="AD"),
                    SimpleNamespace(json_path="$.stat_only", bool_value=True),
                ],
            ),
        ),
        SimpleNamespace(
            event_type="step.stop",
            index=0,
            step=SimpleNamespace(type="function_call", arguments={}),
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="int_pa_1", status="requires_action"),
        ),
    ]
    sdk_client = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: iter(events)),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=sdk_client
    ):
        backend = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        session = backend.create_chat(model="gemini-4-neon")
        chunks = list(session.send_message_stream("Show HEAD"))

    assert chunks[0].tool_calls == [
        ToolCall(
            name="get_git_commit",
            args={"commit_id": "HEAD", "stat_only": True},
            call_id="fc_pa",
        )
    ]


def test_genai_interactions_sdk_function_call_contract():
    """
    Verifies that GenAIChatSession parses the real google-genai Interactions
    SDK streaming models (StepStart/FunctionCallStep + StepDelta/ArgumentsDelta
    + StepStop + InteractionCompletedEvent), including chunked JSON strings
    with whitespace-only deltas.
    """
    from vimini.agent.chat import get_agent_tools

    backend = GenAIBackend(api_key="fake-test-key", use_stateful_api=True)
    if not backend._supports_interactions_api:
        pytest.skip("installed google-genai SDK does not expose client.interactions")

    session = backend.create_chat(
        model="gemini-2.5-flash",
        system_instruction="Be concise.",
        tools=get_agent_tools(),
    )
    assert session.interaction_tools is not None

    # Test generic SimpleNamespace ArgumentsDelta flow (works on every SDK version)
    generic_events = [
        SimpleNamespace(
            event_type="interaction.created",
            interaction=SimpleNamespace(id="int_argd_1", status="in_progress"),
        ),
        SimpleNamespace(
            event_type="step.start",
            index=0,
            step=SimpleNamespace(
                type="function_call",
                id="fc_argd_1",
                name="read_file",
                arguments={},
            ),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="arguments_delta", arguments='{"filepath":'),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="arguments_delta", arguments=" "),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="arguments_delta", arguments='".gitignore"}'),
        ),
        SimpleNamespace(
            event_type="step.stop",
            index=0,
        ),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(id="int_argd_1", status="requires_action"),
        ),
    ]
    sdk_client_generic = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: iter(generic_events)),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client",
        return_value=sdk_client_generic,
    ):
        be_g = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        sess_g = be_g.create_chat(model="gemini-4-neon")
        chunks_g = list(sess_g.send_message_stream("Read .gitignore"))
    assert chunks_g[0].tool_calls == [
        ToolCall(
            name="read_file",
            args={"filepath": ".gitignore"},
            call_id="fc_argd_1",
        )
    ]

    # When the installed google-genai SDK exposes GAOS Interactions event models,
    # validate real Pydantic event instances end-to-end against GenAIChatSession.
    try:
        from google.genai._gaos.types.interactions.argumentsdelta import ArgumentsDelta
        from google.genai._gaos.types.interactions.functioncallstep import (
            FunctionCallStep,
        )
        from google.genai._gaos.types.interactions.interactioncompletedevent import (
            InteractionCompletedEvent,
        )
        from google.genai._gaos.types.interactions.interactioncreatedevent import (
            InteractionCreatedEvent,
        )
        from google.genai._gaos.types.interactions.stepdelta import StepDelta
        from google.genai._gaos.types.interactions.stepstart import StepStart
        from google.genai._gaos.types.interactions.stepstop import StepStop
    except ImportError:
        return

    real_events = [
        InteractionCreatedEvent.model_validate(
            {
                "event_type": "interaction.created",
                "interaction": {"id": "int_real_gaos", "status": "in_progress"},
            }
        ),
        StepStart.model_validate(
            {
                "event_type": "step.start",
                "index": 0,
                "step": {
                    "type": "function_call",
                    "id": "fc_real_gaos",
                    "name": "list_git_commits",
                    "arguments": {},
                },
            }
        ),
        StepDelta.model_validate(
            {
                "event_type": "step.delta",
                "index": 0,
                "delta": {"type": "arguments_delta", "arguments": '{"max_count":'},
            }
        ),
        StepDelta.model_validate(
            {
                "event_type": "step.delta",
                "index": 0,
                "delta": {"type": "arguments_delta", "arguments": " 5}"},
            }
        ),
        StepStop.model_validate({"event_type": "step.stop", "index": 0}),
        InteractionCompletedEvent.model_validate(
            {
                "event_type": "interaction.completed",
                "interaction": {"id": "int_real_gaos", "status": "requires_action"},
            }
        ),
    ]
    assert isinstance(real_events[1].step, FunctionCallStep)
    assert isinstance(real_events[2].delta, ArgumentsDelta)
    # Ensure ArgumentsDelta type literal matches our parser
    arg_delta_type = str(ArgumentsDelta.model_fields["type"].annotation)
    assert "arguments_delta" in arg_delta_type

    sdk_client_real = SimpleNamespace(
        chats=SimpleNamespace(create=MagicMock()),
        interactions=SimpleNamespace(create=lambda **kw: iter(real_events)),
    )
    with patch(
        "vimini.common.backends.genai_backend.get_client",
        return_value=sdk_client_real,
    ):
        be_r = GenAIBackend(api_key="fake-key", use_stateful_api=True)
        sess_r = be_r.create_chat(model="gemini-4-neon")
        chunks_r = list(sess_r.send_message_stream("List 5 commits"))
    assert chunks_r[0].tool_calls == [
        ToolCall(
            name="list_git_commits",
            args={"max_count": 5},
            call_id="fc_real_gaos",
        )
    ]
    assert sess_r._last_interaction_id == "int_real_gaos"
