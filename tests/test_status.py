import io
import json
import os
import queue
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini import handler, main, status, util
from vimini.agent import server
from vimini.agent.chat import ChatSession
from vimini.agent.code import CodeSession
from vimini.agent.review import ReviewSession
from vimini.common.backends.anthropic_backend import AnthropicBackend
from vimini.common.backends.base import StreamChunk, TokenUsage, ToolCall
from vimini.common.backends.genai_backend import GenAIBackend, GenAIChatSession
from vimini.common.backends.proxy_backend import ProxyBackend


class MockVimDictionary:
    def __init__(self, initial=None):
        self._store = dict(initial or {})

    def get(self, key, default=None):
        return self._store.get(key, default)

    def __getitem__(self, key):
        return self._store[key]

    def __setitem__(self, key, value):
        self._store[key] = value


class MockBuffer(list):
    def __init__(self, initial=None, number=1, name=""):
        super().__init__(initial or [])
        self.number = number
        self.name = name
        self.options = {"modifiable": True}
        self.vars = MockVimDictionary()


# --- Phase 1: Backend Usage & History Stats Tests ---


def test_genai_backend_extracts_streaming_and_non_streaming_usage():
    mock_sdk_client = MagicMock()
    meta = SimpleNamespace(
        prompt_token_count=1200,
        candidates_token_count=300,
        thoughts_token_count=150,
        cached_content_token_count=800,
        total_token_count=1650,
    )
    part_thought = SimpleNamespace(thought=True, text="Thinking...")
    part_text = SimpleNamespace(thought=False, text="Answer")
    chunk1 = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part_thought]))],
        usage_metadata=None,
    )
    chunk2 = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part_text]))],
        usage_metadata=meta,
    )
    mock_sdk_client.models.generate_content_stream.return_value = [chunk1, chunk2]
    mock_sdk_client.models.generate_content.return_value = SimpleNamespace(
        text="Commit subject",
        usage_metadata=SimpleNamespace(
            prompt_token_count=400,
            candidates_token_count=50,
            thoughts_token_count=0,
            cached_content_token_count=0,
            total_token_count=450,
        ),
    )

    with patch(
        "vimini.common.backends.genai_backend.get_client", return_value=mock_sdk_client
    ):
        backend = GenAIBackend(api_key="test-key")
        chunks = list(backend.generate_content_stream("Hi", model="gemini-test"))
        assert len(chunks) == 2
        assert chunks[0].thought == "Thinking..."
        assert chunks[0].usage is None
        assert chunks[1].text == "Answer"
        assert chunks[1].usage == TokenUsage(
            input_tokens=1200,
            output_tokens=300,
            thought_tokens=150,
            cache_read_tokens=800,
            cache_creation_tokens=0,
            total_tokens=1650,
        )

        text = backend.generate_content("Make commit", model="gemini-test")
        assert text == "Commit subject"
        assert backend.get_last_usage() == TokenUsage(
            input_tokens=400,
            output_tokens=50,
            total_tokens=450,
        )


def test_genai_chat_session_usage_and_history_stats():
    mock_sdk_client = MagicMock()
    mock_sdk_chat = MagicMock()
    mock_sdk_client.chats.create.return_value = mock_sdk_chat

    meta = SimpleNamespace(
        prompt_token_count=500,
        candidates_token_count=100,
        thoughts_token_count=20,
        cached_content_token_count=250,
        total_token_count=620,
    )
    mock_sdk_chat.send_message_stream.return_value = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[SimpleNamespace(thought=False, text="Hello")]
                    )
                )
            ],
            usage_metadata=meta,
        )
    ]
    mock_sdk_chat.get_history.return_value = [
        SimpleNamespace(role="user", parts=[SimpleNamespace(text="Hi there")]),
        SimpleNamespace(role="model", parts=[SimpleNamespace(text="Hello!")]),
    ]

    session = GenAIChatSession(mock_sdk_client, model="gemini-test")
    chunks = list(session.send_message_stream("Hi there"))
    assert len(chunks) == 1
    assert chunks[0].usage is not None
    assert chunks[0].usage.input_tokens == 500
    assert chunks[0].usage.cache_read_tokens == 250

    stats = session.get_history_stats()
    assert stats["message_count"] == 2
    assert stats["approx_chars"] == len("Hi there") + len("Hello!")
    assert stats["role_counts"] == {"user": 1, "model": 1}


def test_anthropic_backend_extracts_usage_with_cache_normalization_and_history_stats():
    backend = AnthropicBackend(api_key="sk-ant-test")
    session = backend.create_chat(model="claude-test", system_instruction="Be concise")

    sse_events = [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 1000,
                    "cache_creation_input_tokens": 300,
                    "output_tokens": 1,
                }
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
            "delta": {"type": "text_delta", "text": "Hello world"},
        },
        {
            "type": "message_delta",
            "usage": {"output_tokens": 45},
        },
        {"type": "message_stop"},
    ]
    raw_sse = b"".join(
        f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in sse_events
    )

    with patch.object(backend, "_make_request", return_value=io.BytesIO(raw_sse)):
        chunks = list(session.send_message_stream("Explain this"))

    assert chunks[0].text == "Hello world"
    assert chunks[-1].usage == TokenUsage(
        input_tokens=1500,  # 200 + 1000 + 300
        output_tokens=45,
        thought_tokens=0,
        cache_read_tokens=1000,
        cache_creation_tokens=300,
        total_tokens=1545,
    )

    stats = session.get_history_stats()
    assert stats["message_count"] == 2
    assert stats["role_counts"] == {"user": 1, "assistant": 1}
    assert stats["approx_chars"] >= len("Explain this") + len("Hello world")


def test_proxy_backend_stream_usage_and_stream_options_fallback():
    backend = ProxyBackend(api_key="sk-test", use_stateful_api=False)
    session = backend.create_chat(model="gpt-4o", system_instruction="System prompt")

    sse_events = [
        {"choices": [{"delta": {"content": "Hi"}}]},
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 900,
                "completion_tokens": 120,
                "total_tokens": 1020,
                "prompt_tokens_details": {"cached_tokens": 600},
                "completion_tokens_details": {"reasoning_tokens": 30},
            },
        },
    ]
    raw_sse = (
        b"".join(f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in sse_events)
        + b"data: [DONE]\n\n"
    )

    # First call rejects stream_options with 400; backend should retry without it
    calls = []

    def fake_make_request(endpoint, data=None, stream=False):
        calls.append(dict(data or {}))
        if "stream_options" in (data or {}):
            raise RuntimeError("ProxyAPI HTTP error 400: unsupported stream_options")
        return io.BytesIO(raw_sse)

    with patch.object(backend, "_make_request", side_effect=fake_make_request):
        chunks = list(session.send_message_stream("Hello"))

    assert len(calls) == 2
    assert calls[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in calls[1]
    assert backend._supports_stream_usage is False

    assert chunks[0].text == "Hi"
    assert chunks[-1].usage == TokenUsage(
        input_tokens=900,
        output_tokens=120,
        thought_tokens=30,
        cache_read_tokens=600,
        cache_creation_tokens=0,
        total_tokens=1020,
    )

    # System message is excluded from conversation history count
    stats = session.get_history_stats()
    assert stats["message_count"] == 2
    assert stats["role_counts"] == {"user": 1, "assistant": 1}


# --- Phase 2: Agent Session & Server Telemetry Tests ---


def test_chat_session_telemetry_snapshot_tracks_tokens_caches_history_and_tools():
    res_q = queue.Queue()
    conn = object()
    recorded_usages = []
    session = ChatSession(
        "42",
        res_q,
        agent_config={"backend": "Anthropic", "model": "claude-sonnet"},
        request={"project_root": "/tmp/myrepo"},
    )
    session._on_usage_recorded = recorded_usages.append

    mock_backend_chat = MagicMock()
    mock_backend_chat.has_history.return_value = False
    mock_backend_chat.get_session_mode.return_value = "stateful (responses)"
    mock_backend_chat.get_history_stats.return_value = {
        "message_count": 4,
        "approx_chars": 4096,
        "role_counts": {"user": 2, "assistant": 2},
    }
    mock_backend_chat.send_message_stream.side_effect = [
        [
            StreamChunk(thought="Checking file..."),
            StreamChunk(
                tool_calls=[ToolCall(name="read_file", args={"filepath": "a.py"})],
                usage=TokenUsage(
                    input_tokens=2000,
                    output_tokens=80,
                    thought_tokens=40,
                    cache_read_tokens=1500,
                    cache_creation_tokens=200,
                    total_tokens=2080,
                ),
            ),
        ],
        [
            StreamChunk(
                text="Looks good!",
                usage=TokenUsage(
                    input_tokens=2600,
                    output_tokens=120,
                    cache_read_tokens=2100,
                    total_tokens=2720,
                ),
            )
        ],
    ]
    session.session = mock_backend_chat
    session.project_root = "/tmp/myrepo"
    # Pre-queue user approval for the read_file tool call
    session.cmd_queue.put(("42", {"approved": True}, conn))

    with patch("vimini.agent.chat.read_file", return_value="print('hi')"):
        session._process_command(
            "42", {"prompt": "Inspect a.py", "project_root": "/tmp/myrepo"}, conn
        )

    snap = session.get_status_snapshot()
    assert snap["id"] == "42"
    assert snap["method"] == "chat"
    assert snap["state"] == "idle"
    assert snap["project_name"] == "myrepo"
    assert snap["backend"] == "Anthropic"
    assert snap["model"] == "claude-sonnet"
    assert snap["session_mode"] == "stateful (responses)"
    assert snap["user_turns"] == 1
    assert snap["api_calls"] == 2
    assert snap["total_usage"]["input_tokens"] == 4600
    assert snap["total_usage"]["output_tokens"] == 200
    assert snap["total_usage"]["thought_tokens"] == 40
    assert snap["total_usage"]["cache_read_tokens"] == 3600
    assert snap["total_usage"]["cache_creation_tokens"] == 200
    assert snap["last_usage"]["input_tokens"] == 2600
    assert snap["history"]["message_count"] == 4
    assert snap["history"]["approx_chars"] == 4096
    assert snap["tool_calls"]["total"] == 1
    assert snap["tool_calls"]["approved"] == 1
    assert snap["tool_calls"]["last_tool"] == "read_file"
    assert snap["last_response_duration"] is not None
    assert len(recorded_usages) == 2


def test_chat_session_falls_back_to_estimated_usage_when_provider_omits_it():
    res_q = queue.Queue()
    conn = object()
    session = ChatSession("43", res_q, agent_config={"backend": "Proxy", "model": "m"})
    mock_backend_chat = MagicMock()
    mock_backend_chat.has_history.return_value = False
    mock_backend_chat.get_history_stats.return_value = {
        "message_count": 2,
        "approx_chars": 80,
        "role_counts": {"user": 1, "assistant": 1},
    }
    mock_backend_chat.send_message_stream.return_value = [StreamChunk(text="A" * 40)]
    session.session = mock_backend_chat
    session.project_root = "/tmp/repo"

    session._process_command("43", {"prompt": "B" * 80}, conn)

    snap = session.get_status_snapshot()
    assert snap["last_usage"]["estimated"] is True
    assert snap["last_usage"]["output_tokens"] == 10
    assert snap["total_usage"]["estimated_calls"] == 1


def test_code_and_review_session_telemetry_snapshots():
    res_q = queue.Queue()
    conn = object()

    # CodeSession
    code_sess = CodeSession(
        "50", res_q, agent_config={"backend": "Gemini", "model": "gemini-flash"}
    )
    mock_client = MagicMock()
    mock_client.upload_context_files.return_value = [
        SimpleNamespace(display_name="REPO:a.py", size_bytes=2048)
    ]
    mock_client.generate_content_stream.return_value = [
        StreamChunk(
            text='{"files": []}',
            usage=TokenUsage(input_tokens=1000, output_tokens=20, total_tokens=1020),
        )
    ]
    with patch("vimini.agent.code.get_client", return_value=mock_client):
        code_sess._process_command(
            "50",
            {"prompt": "Refactor foo", "project_root": "/tmp/repo"},
            conn,
        )
    code_snap = code_sess.get_status_snapshot()
    assert code_snap["method"] == "code"
    assert code_snap["state"] == "completed"
    assert code_snap["prompt_preview"] == "Refactor foo"
    assert code_snap["context_file_count"] == 1
    assert code_snap["context_bytes"] == 2048
    assert code_snap["total_usage"]["input_tokens"] == 1000

    # ReviewSession
    rev_sess = ReviewSession(
        "51", res_q, agent_config={"backend": "Gemini", "model": "gemini-flash"}
    )
    mock_rev_client = MagicMock()
    del mock_rev_client.chats
    mock_rev_chat = MagicMock()
    mock_rev_chat.send_message_stream.return_value = [
        StreamChunk(
            text="No issues found.",
            usage=TokenUsage(input_tokens=700, output_tokens=30, total_tokens=730),
        )
    ]
    mock_rev_client.create_chat.return_value = mock_rev_chat
    with (
        patch("vimini.agent.review.get_client", return_value=mock_rev_client),
        patch(
            "vimini.agent.review.temporary_git_worktree",
            return_value=MagicMock(
                __enter__=lambda s: "/tmp/repo", __exit__=lambda s, *a: False
            ),
        ),
    ):
        rev_sess._process_command(
            "51",
            {
                "prompt": "Check bugs",
                "review_content": "diff",
                "project_root": "/tmp/repo",
                "max_turns": 15,
            },
            conn,
        )
    rev_snap = rev_sess.get_status_snapshot()
    assert rev_snap["method"] == "review"
    assert rev_snap["review_mode"] == "interactive"
    assert rev_snap["max_turns"] == 15
    assert rev_snap["state"] == "completed"
    assert rev_snap["total_usage"]["input_tokens"] == 700


def test_server_status_rpc_and_recent_jobs_without_self_pollution():
    server.reset_telemetry(socket_path="/tmp/test.sock")
    server.AGENT_CONFIG.clear()
    server.AGENT_CONFIG.update({"backend": "Anthropic", "model": "claude-test"})
    with server._sessions_lock:
        server._sessions.clear()

    res_q = queue.Queue()
    conn = object()

    mock_client = MagicMock()
    mock_client.generate_content.return_value = "Fix status reporting"
    mock_client.get_last_usage.return_value = TokenUsage(
        input_tokens=300, output_tokens=25, total_tokens=325
    )

    with patch.object(server, "get_client", return_value=mock_client):
        server.execute_function(
            "commit_1", "commit", {"prompt": "diff..."}, res_q, conn
        )

    # Drain commit response
    _, commit_resp = res_q.get_nowait()
    assert commit_resp[1]["result"]["text"] == "Fix status reporting"

    # Query status twice; status calls must NOT increment requests or recent_jobs
    server.handle_incoming_request("status", "status", {}, res_q, conn)
    _, status_resp1 = res_q.get_nowait()
    server.handle_incoming_request("status", "status", {}, res_q, conn)
    _, status_resp2 = res_q.get_nowait()

    snap = status_resp2[1]["result"]
    assert snap["status"] == "ok"
    assert snap["socket_path"] == "/tmp/test.sock"
    assert snap["agent_config"] == {"backend": "Anthropic", "model": "claude-test"}
    assert snap["totals"]["requests"] == 1
    assert snap["totals"]["input_tokens"] == 300
    assert snap["totals"]["output_tokens"] == 25
    assert len(snap["recent_jobs"]) == 1
    assert snap["recent_jobs"][0]["method"] == "commit"
    assert snap["recent_jobs"][0]["status"] == "ok"
    assert "project_config" in snap["caches"]


# --- Phase 3: Frontend Formatting, Rendering, Handler & Navigation Tests ---


def test_status_formatting_helpers():
    assert status.format_tokens(0) == "0"
    assert status.format_tokens(850) == "850"
    assert status.format_tokens(48200) == "48.2k"
    assert status.format_tokens(1250000) == "1.25M"
    assert status.format_tokens(1500, estimated=True) == "~1.5k"

    assert status.format_bytes(512) == "512 B"
    assert status.format_bytes(2048) == "2.0 KB"
    assert status.format_bytes(2 * 1024 * 1024) == "2.0 MB"

    assert status.format_duration(0.25) == "250ms"
    assert status.format_duration(3.4) == "3.4s"
    assert status.format_duration(134) == "2m 14s"
    assert status.format_duration(4440) == "1h 14m"

    now = 1000.0
    assert status.format_age(999.5, now=now) == "just now"
    assert status.format_age(988.0, now=now) == "12s ago"
    assert status.format_age(880.0, now=now) == "2m ago"

    assert status.format_cache_ratio(800, 1000) == "80.0%"
    assert status.format_cache_ratio(0, 1000) is None


def test_build_status_lines_full_snapshot_and_job_line_map():
    now = 2000.0
    agent_snapshot = {
        "pid": 12345,
        "uptime": 4440,
        "connected_clients": 1,
        "agent_config": {"backend": "Anthropic", "model": "claude-sonnet"},
        "totals": {
            "requests": 10,
            "errors": 0,
            "input_tokens": 50000,
            "output_tokens": 4200,
            "thought_tokens": 800,
            "cache_read_tokens": 40000,
            "cache_creation_tokens": 5000,
            "total_tokens": 55000,
        },
        "caches": {
            "project_config": {
                "data_cache_entries": 2,
                "path_cache_entries": 2,
                "max_entries": 16,
            }
        },
        "sessions": [
            {
                "id": "3",
                "method": "chat",
                "project_name": "vimini",
                "backend": "Anthropic",
                "model": "claude-sonnet",
                "session_mode": "stateless",
                "state": "idle",
                "state_detail": "",
                "state_since": now - 15,
                "created_at": now - 300,
                "last_activity_at": now - 15,
                "user_turns": 4,
                "api_calls": 9,
                "error_count": 0,
                "system_prompt_chars": 4096,
                "tool_count": 11,
                "history": {"message_count": 18, "approx_chars": 102400},
                "last_usage": {"input_tokens": 18500, "output_tokens": 300},
                "total_usage": {
                    "input_tokens": 48000,
                    "output_tokens": 3900,
                    "thought_tokens": 800,
                    "cache_read_tokens": 40000,
                    "cache_creation_tokens": 5000,
                    "estimated_calls": 0,
                },
                "last_response_duration": 3.2,
                "last_ttft": 0.6,
                "last_tokens_per_sec": 45.0,
                "tool_calls": {
                    "total": 5,
                    "approved": 4,
                    "denied": 1,
                    "failed": 0,
                    "last_tool": "read_file",
                },
            },
            {
                "id": "5",
                "method": "review",
                "review_mode": "batch",
                "total_commits": 8,
                "current_commit_index": 3,
                "current_commit_sha": "abc1234",
                "current_turn": 4,
                "max_turns": 30,
                "state": "running_tool",
                "state_detail": "git_diff",
                "state_since": now - 2,
                "created_at": now - 30,
                "last_activity_at": now - 1,
                "total_usage": {"input_tokens": 12000, "output_tokens": 800},
                "tool_calls": {"total": 3},
            },
        ],
        "active_requests": [
            {
                "id": "7",
                "method": "commit",
                "started_at": now - 2.0,
                "model": "claude-sonnet",
            }
        ],
        "recent_jobs": [
            {
                "id": "2",
                "method": "code",
                "status": "completed",
                "duration": 9.5,
                "finished_at": now - 120,
                "usage": {"input_tokens": 15000, "output_tokens": 1200},
            }
        ],
    }
    client_state = {
        "channel_status": "open",
        "backend": "Anthropic",
        "api_type": "anthropic",
        "endpoint": "https://api.anthropic.com",
        "model": "claude-sonnet",
        "job_buffers": {"3": 14, "5": 22},
        "legacy_jobs": [{"id": "9", "name": "Ripgrep: TODO", "status": "Modifying..."}],
    }

    lines, line_job_map = status.build_status_lines(
        agent_snapshot=agent_snapshot, client_state=client_state, now=now
    )
    text = "\n".join(lines)

    assert "PID 12345" in text
    assert "Channel: open" in text
    assert "Cache R: 40.0k (80.0%)" in text
    assert "Active Chat Sessions (1)" in text
    assert "[3] Chat (vimini)" in text
    assert "Anthropic / claude-sonnet [stateless]" in text
    assert "Buf #14" in text
    assert "18.5k tok (last prompt)" in text
    assert "History: 18 msgs (100.0 KB)" in text
    assert "4 turns (9 API calls)" in text
    assert "Cache R 40.0k (83.3%) / W 5.0k" in text
    assert "5 calls (4 ok, 1 denied), last: read_file" in text
    assert "Active Jobs (3)" in text
    assert "[5] Review (batch, commit 3/8, abc1234, turn 4/30)" in text
    assert "[7] commit" in text
    assert "[9] Ripgrep: TODO (local)" in text
    assert "Recent Jobs (last 1)" in text
    assert "[2] code" in text
    assert "3" in line_job_map.values()
    assert "5" in line_job_map.values()


def test_status_channel_handler_and_in_flight_dedup():
    import vim

    handler.clear_handlers()
    status.reset_status_state()
    buf = MockBuffer([], number=99, name=status.STATUS_BUFFER_NAME)

    with (
        patch.object(vim, "buffers", [buf]),
        patch.object(
            vim,
            "eval",
            side_effect=lambda expr: (
                "1"
                if "bufwinnr" in expr or "exists(" in expr or expr == "winnr()"
                else "open"
                if "ch_status" in expr
                else {"lnum": 1, "topline": 1}
                if "winsaveview" in expr
                else "0"
            ),
        ),
        patch.object(vim, "command"),
        patch("vimini.util.send_channel_request", return_value=True) as mock_send,
    ):
        # First request sends RPC
        status.request_status_update(force=False)
        assert mock_send.call_count == 1
        assert mock_send.call_args[0][0]["method"] == "status"

        # Second immediate non-forced poll is deduplicated while in-flight
        status.request_status_update(force=False)
        assert mock_send.call_count == 1

        # Deliver response via channel dispatcher
        main.handle_channel_message(
            {
                "id": "status",
                "result": {
                    "status": "ok",
                    "pid": 777,
                    "uptime": 12.0,
                    "agent_config": {"backend": "Gemini", "model": "gemini-flash"},
                    "totals": {"requests": 0, "errors": 0},
                    "sessions": [],
                    "active_requests": [],
                    "recent_jobs": [],
                },
            }
        )
        assert handler.get_handler("status") is None
        assert any("PID 777" in line for line in buf)

        # Now that previous request completed, next poll sends again
        status.request_status_update(force=False)
        assert mock_send.call_count == 2


def test_request_status_update_stops_timer_when_hidden():
    import vim

    status.reset_status_state()
    buf = MockBuffer([], number=99, name=status.STATUS_BUFFER_NAME)

    with (
        patch.object(vim, "buffers", [buf]),
        patch.object(vim, "eval", return_value="-1"),
        patch.object(vim, "command") as mock_cmd,
    ):
        status.request_status_update()
        mock_cmd.assert_called_with("call ViminiInternalStopStatusTimer()")


def test_jump_to_selected_job_switches_to_matching_buffer():
    import vim

    status.reset_status_state()
    chat_buf = MockBuffer([], number=14, name="[3] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "3"
    status._LINE_JOB_MAP = {10: "3"}

    mock_win = MagicMock()
    mock_win.cursor = (10, 0)

    with (
        patch.object(vim, "buffers", [chat_buf]),
        patch.object(vim.current, "window", mock_win),
        patch.object(vim, "eval", return_value="2"),
        patch.object(vim, "command") as mock_cmd,
    ):
        status.jump_to_selected_job()
        mock_cmd.assert_called_once_with("2wincmd w")


def test_build_status_lines_handles_vim_stringified_numbers_and_bools():
    now = 2000.0
    agent_snapshot = {
        "pid": "12345",
        "uptime": "120.5",
        "connected_clients": "1",
        "totals": {
            "requests": "4",
            "errors": "0",
            "input_tokens": "10000",
            "output_tokens": "500",
            "thought_tokens": "100",
            "cache_read_tokens": "8000",
            "cache_creation_tokens": "200",
        },
        "sessions": [
            {
                "id": "3",
                "method": "chat",
                "project_name": "vimini",
                "state": "idle",
                "state_since": "1985.0",
                "created_at": "1700.0",
                "last_activity_at": "1985.0",
                "user_turns": "2",
                "api_calls": "3",
                "error_count": "0",
                "system_prompt_chars": "2048",
                "tool_count": "5",
                "history": {"message_count": "6", "approx_chars": "4096"},
                "last_usage": {"input_tokens": "3000", "estimated": "0"},
                "total_usage": {
                    "input_tokens": "9000",
                    "output_tokens": "400",
                    "thought_tokens": "50",
                    "cache_read_tokens": "7000",
                    "cache_creation_tokens": "200",
                    "estimated_calls": "0",
                },
                "last_response_duration": "1.5",
                "last_ttft": "0.3",
                "last_tokens_per_sec": "40.0",
                "tool_calls": {
                    "total": "2",
                    "approved": "2",
                    "denied": "0",
                    "failed": "0",
                    "last_tool": "read_file",
                },
            }
        ],
        "active_requests": [
            {"id": "8", "method": "commit", "started_at": "1998.0", "model": "m"}
        ],
        "recent_jobs": [
            {
                "id": "1",
                "method": "commit",
                "status": "ok",
                "duration": "1.2",
                "finished_at": "1950.0",
                "usage": {
                    "input_tokens": "500",
                    "output_tokens": "50",
                    "estimated": "0",
                    "estimated_calls": "0",
                },
            }
        ],
    }
    lines, _ = status.build_status_lines(
        agent_snapshot=agent_snapshot,
        client_state={"channel_status": "open"},
        now=now,
    )
    text = "\n".join(lines)
    assert "Cache R: 8.0k (80.0%), W: 200" in text
    assert "3.0k tok (last prompt)" in text
    assert "~3.0k" not in text
    assert "Thought 50" in text
    assert "2 calls (2 ok), last: read_file" in text


def test_status_channel_handler_accepts_json_encoded_channel_message():
    import vim

    handler.clear_handlers()
    status.reset_status_state()
    buf = MockBuffer([], number=99, name=status.STATUS_BUFFER_NAME)
    h = status.StatusChannelHandler(status.STATUS_REQUEST_ID)
    handler.register_handler(status.STATUS_REQUEST_ID, h)

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "status",
            "result": {
                "status": "ok",
                "pid": 4321,
                "uptime": 55.0,
                "totals": {
                    "requests": 2,
                    "errors": 0,
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "thought_tokens": 0,
                    "cache_read_tokens": 500,
                    "cache_creation_tokens": 0,
                },
                "sessions": [],
                "active_requests": [],
                "recent_jobs": [],
            },
        }
    )

    with (
        patch.object(vim, "buffers", [buf]),
        patch.object(
            vim,
            "eval",
            side_effect=lambda expr: (
                "1"
                if "bufwinnr" in expr or "exists(" in expr or expr == "winnr()"
                else "open"
                if "ch_status" in expr
                else {"lnum": "1", "topline": "1", "col": "0"}
                if "winsaveview" in expr
                else "0"
            ),
        ),
        patch.object(vim, "command") as mock_cmd,
    ):
        main.handle_channel_message(payload)

    assert handler.get_handler("status") is None
    text = "\n".join(buf)
    assert "PID 4321" in text
    assert "Cache R: 500 (50.0%)" in text

    winrestview_calls = [
        c.args[0]
        for c in mock_cmd.call_args_list
        if c.args and "winrestview" in c.args[0]
    ]
    assert len(winrestview_calls) == 1
    # Restored view dict values must be coerced to ints, not strings
    assert '\\"lnum\\": 1' in winrestview_calls[0]
    assert '\\"col\\": 0' in winrestview_calls[0]
