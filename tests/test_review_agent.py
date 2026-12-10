import sys
from datetime import datetime
import os
import pytest
from unittest.mock import MagicMock, patch, call
from google.genai import types

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini.agent.review import (
    ToolResponse,
    DEFAULT_MAX_TURNS,
    _construct_review_prompt,
    _execute_review_stream,
    ReviewSession,
)


def make_mock_chunk(text=None, thought=None, function_call=None):
    parts = []
    if thought:
        thought_part = MagicMock()
        thought_part.thought = True
        thought_part.text = thought
        thought_part.function_call = None
        parts.append(thought_part)
    if text:
        text_part = MagicMock()
        text_part.thought = False
        text_part.text = text
        text_part.function_call = None
        parts.append(text_part)
    if function_call:
        fc_part = MagicMock()
        fc_part.thought = False
        fc_part.function_call = function_call
        parts.append(fc_part)

    candidate = MagicMock()
    candidate.content = MagicMock()
    candidate.content.parts = parts

    chunk = MagicMock()
    chunk.candidates = [candidate]
    chunk.text = None
    return chunk


def test_execute_review_stream_interactive_streams():
    mock_session = MagicMock()
    mock_session._check_running.return_value = True

    chunk1 = make_mock_chunk(thought="Analyzing the diff...")
    chunk2 = make_mock_chunk(text="Looks good to me.")

    mock_chat = MagicMock()
    mock_chat.send_message_stream.return_value = [chunk1, chunk2]

    res = _execute_review_stream(
        session=mock_session,
        req_id="123",
        conn="conn1",
        chat_session=mock_chat,
        initial_prompt="Review this",
        project_root="/repo",
        verbose=True,
        save=False,
    )

    assert res == ""

    assert mock_session.send_response.call_count == 2
    mock_session.send_response.assert_has_calls(
        [
            call(
                "123",
                "conn1",
                result={
                    "status": "thought",
                    "thought": "Analyzing the diff...",
                    "verbose": True,
                },
            ),
            call(
                "123",
                "conn1",
                result={"status": "chunk", "text": "Looks good to me."},
            ),
        ]
    )


def test_execute_review_stream_batch_mode_batches_output():
    mock_session = MagicMock()
    mock_session._check_running.return_value = True

    chunk1 = make_mock_chunk(thought="Analyzing the diff...")
    chunk2 = make_mock_chunk(text="Commit review content part 1. ")
    chunk3 = make_mock_chunk(text="Commit review content part 2.")

    mock_chat = MagicMock()
    mock_chat.send_message_stream.return_value = [chunk1, chunk2, chunk3]

    res = _execute_review_stream(
        session=mock_session,
        req_id="456",
        conn="conn2",
        chat_session=mock_chat,
        initial_prompt="Review commit",
        project_root="/repo",
        verbose=True,
        save=True,
    )

    # Batched content is accumulated and returned
    assert res == "Commit review content part 1. Commit review content part 2."
    # Neither thought nor chunk should be sent to client when save=True
    mock_session.send_response.assert_not_called()


def test_execute_review_stream_tool_calls_interactive():
    mock_session = MagicMock()
    mock_session._check_running.return_value = True

    # First turn: model requests tool execution
    tool_call = MagicMock()
    tool_call.name = "read_file"
    tool_call.args = {"filepath": "foo.py"}
    chunk1 = make_mock_chunk(function_call=tool_call)

    # Second turn: model provides final review
    chunk2 = make_mock_chunk(text="Reviewed foo.py successfully.")

    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [chunk1],
        [chunk2],
    ]

    with patch("vimini.agent.review.read_file", return_value="file contents here"):
        res = _execute_review_stream(
            session=mock_session,
            req_id="789",
            conn="conn3",
            chat_session=mock_chat,
            initial_prompt="Review file",
            project_root="/repo",
            verbose=False,
            save=False,
        )

    assert res == ""
    # Verifies tool_use_requested sent and chunk sent
    assert mock_session.send_response.call_count == 2
    call1 = mock_session.send_response.call_args_list[0]
    assert call1[0][0] == "789"
    assert call1[1]["result"]["status"] == "tool_use_requested"
    assert call1[1]["result"]["tool"] == "read_file"
    assert call1[1]["result"]["args"] == {"filepath": "foo.py"}

    call2 = mock_session.send_response.call_args_list[1]
    assert call2[0][0] == "789"
    assert call2[1]["result"]["status"] == "chunk"
    assert call2[1]["result"]["text"] == "Reviewed foo.py successfully."


def test_execute_review_stream_tool_calls_batch_save():
    mock_session = MagicMock()
    mock_session._check_running.return_value = True

    tool_call = MagicMock()
    tool_call.name = "list_directory"
    tool_call.args = {"directory_path": "src"}
    chunk1 = make_mock_chunk(function_call=tool_call)
    chunk2 = make_mock_chunk(text="Batch review output.")

    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [chunk1],
        [chunk2],
    ]

    with patch("vimini.agent.review.list_directory", return_value="foo.py\nbar.py"):
        res = _execute_review_stream(
            session=mock_session,
            req_id="999",
            conn="conn4",
            chat_session=mock_chat,
            initial_prompt="Review dir",
            project_root="/repo",
            verbose=False,
            save=True,
            commit_sha="abcdef123456",
        )

    assert res == "Batch review output."
    # When save=True, only progress status is sent for tool call; no chunks sent
    assert mock_session.send_response.call_count == 1
    call1 = mock_session.send_response.call_args_list[0]
    assert call1[1]["result"]["status"] == "progress"
    assert "Commit abcdef1" in call1[1]["result"]["message"]
    assert "list_directory" in call1[1]["result"]["message"]


def test_review_session_interactive_dispatches_properly():
    session = ReviewSession("req_int", MagicMock())
    session.send_response = MagicMock()
    session._check_running = MagicMock(return_value=True)

    mock_client = MagicMock()
    mock_chat = MagicMock()
    mock_client.chats.create.return_value = mock_chat

    chunk = make_mock_chunk(text="Interactive review result")
    mock_chat.send_message_stream.return_value = [chunk]

    with (
        patch("vimini.agent.review.get_client", return_value=mock_client),
        patch("vimini.agent.review.temporary_git_worktree") as mock_wt,
    ):
        mock_wt.return_value.__enter__.return_value = "/repo"
        session._process_command(
            "req_int", {"batch": False, "save": False, "prompt": "Hi"}, "c1"
        )

    # Verify chunk was streamed and completed sent
    assert session.send_response.call_count == 2
    assert session.send_response.call_args_list[0][1]["result"]["status"] == "chunk"
    assert session.send_response.call_args_list[1][1]["result"]["status"] == "completed"


def test_review_session_batch_dispatches_when_save_or_batch_flag():
    session = ReviewSession("req_batch", MagicMock())
    session.send_response = MagicMock()
    session._handle_batch_review = MagicMock()
    session._handle_interactive_review = MagicMock()

    session._process_command("req_batch", {"batch": True}, "c1")
    session._handle_batch_review.assert_called_once_with(
        "req_batch", {"batch": True}, "c1"
    )
    session._handle_interactive_review.assert_not_called()

    session._handle_batch_review.reset_mock()
    session._process_command("req_batch", {"save": True}, "c1")
    session._handle_batch_review.assert_called_once_with(
        "req_batch", {"save": True}, "c1"
    )
    session._handle_interactive_review.assert_not_called()


def test_construct_review_prompt_max_turns():
    assert DEFAULT_MAX_TURNS == 30

    prompt_default = _construct_review_prompt(
        "Prompt", "diff", "buffer", security_focus=False
    )
    assert "maximum limit of 30 tool iterations" in prompt_default

    prompt_custom = _construct_review_prompt(
        "Prompt", "diff", "buffer", security_focus=False, max_turns=50
    )
    assert "maximum limit of 50 tool iterations" in prompt_custom


def test_construct_review_prompt_includes_current_time():
    prompt_custom = _construct_review_prompt(
        "Prompt",
        "diff",
        "buffer",
        security_focus=False,
        current_time="2026-10-29 14:30:00 +0000",
    )
    assert "The current date and time is 2026-10-29 14:30:00 +0000." in prompt_custom
    assert "Use this as the reference for the current time" in prompt_custom

    prompt_default = _construct_review_prompt(
        "Prompt", "diff", "buffer", security_focus=False
    )
    assert "The current date and time is" in prompt_default
    assert str(datetime.now().year) in prompt_default


def test_execute_review_stream_reaches_max_turns():
    mock_session = MagicMock()
    mock_session._check_running.return_value = True

    tool_call = MagicMock()
    tool_call.name = "read_file"
    tool_call.args = {"filepath": "foo.py"}
    chunk = make_mock_chunk(function_call=tool_call)

    mock_chat = MagicMock()
    mock_chat.send_message_stream.return_value = [chunk]

    with patch("vimini.agent.review.read_file", return_value="file contents"):
        res = _execute_review_stream(
            session=mock_session,
            req_id="limit_test",
            conn="conn_limit",
            chat_session=mock_chat,
            initial_prompt="Review file",
            project_root="/repo",
            max_turns=2,
        )

    assert res == ""
    # Initial call (turn 0 -> turn 1), tool executed.
    # Second call (turn 1 -> turn 2 = max_turns), tool executed with limit note appended.
    # Third call (turn 2 -> turn 3 > max_turns), loop breaks before tool execution.
    assert mock_chat.send_message_stream.call_count == 3
    assert mock_session.limit_reached is True
    assert any(
        "Review stopped: Maximum tool iteration limit (2) reached" in str(c)
        for c in mock_session.send_response.call_args_list
    )


def test_execute_review_stream_batch_reaches_max_turns_accumulates_notice():
    mock_session = MagicMock()
    mock_session._check_running.return_value = True

    tool_call = MagicMock()
    tool_call.name = "list_directory"
    tool_call.args = {"directory_path": "."}
    chunk = make_mock_chunk(function_call=tool_call)

    mock_chat = MagicMock()
    mock_chat.send_message_stream.return_value = [chunk]

    with patch("vimini.agent.review.list_directory", return_value="foo.txt\n"):
        res = _execute_review_stream(
            session=mock_session,
            req_id="batch_limit",
            conn="conn_bl",
            chat_session=mock_chat,
            initial_prompt="Review dir",
            project_root="/repo",
            save=True,
            max_turns=1,
        )

    assert mock_session.limit_reached is True
    assert "[Review stopped: Maximum tool iteration limit (1) reached.]" in res


def test_execute_review_stream_countdown_notes():
    mock_session = MagicMock()
    mock_session._check_running.return_value = True

    tool_call = MagicMock()
    tool_call.name = "read_file"
    tool_call.args = {"filepath": "test.py"}
    chunk1 = make_mock_chunk(function_call=tool_call)
    chunk2 = make_mock_chunk(text="Done")

    mock_chat = MagicMock()
    captured_inputs = []

    def mock_send(inp):
        captured_inputs.append(inp)
        if len(captured_inputs) == 1:
            return [chunk1]
        return [chunk2]

    mock_chat.send_message_stream.side_effect = mock_send

    # Test turn 5 of 10 (turn >= 10 // 2): mid-way reminder
    with patch("vimini.agent.review.read_file", return_value="content"):
        _execute_review_stream(
            session=mock_session,
            req_id="cd_test",
            conn="conn_cd",
            chat_session=mock_chat,
            initial_prompt="Review file",
            project_root="/repo",
            max_turns=2,  # turn 1 of 2: remaining = 1 <= 3 -> wrap up note
        )

    # Input to second call should be ToolResponse with wrap up note
    tool_responses = captured_inputs[1]
    assert isinstance(tool_responses, list)
    assert len(tool_responses) == 1
    resp_str = tool_responses[0].response["result"]
    assert "Wrap up code inspections and prepare to conclude your review" in resp_str


def test_review_session_interactive_reports_limit_reached():
    session = ReviewSession("req_lr", MagicMock())
    session.send_response = MagicMock()
    session._check_running = MagicMock(return_value=True)

    mock_client = MagicMock()
    mock_chat = MagicMock()
    mock_client.chats.create.return_value = mock_chat

    def fake_stream(sess, *args, **kwargs):
        sess.limit_reached = True
        return ""

    with (
        patch("vimini.agent.review.get_client", return_value=mock_client),
        patch("vimini.agent.review.temporary_git_worktree") as mock_wt,
        patch("vimini.agent.review._execute_review_stream", side_effect=fake_stream),
    ):
        mock_wt.return_value.__enter__.return_value = "/repo"
        session._handle_interactive_review("req_lr", {"prompt": "p"}, "c1")

    assert session.send_response.call_count == 1
    call_res = session.send_response.call_args[1]["result"]
    assert call_res["status"] == "completed"
    assert call_res["limit_reached"] is True
    assert call_res["max_turns"] == DEFAULT_MAX_TURNS


def test_review_session_max_turns_from_params_and_config():
    session = ReviewSession(
        "req_mt",
        MagicMock(),
        agent_config={"max_turns": 45},
    )
    session.send_response = MagicMock()
    session._check_running = MagicMock(return_value=True)

    mock_client = MagicMock()
    mock_chat = MagicMock()
    mock_client.chats.create.return_value = mock_chat
    mock_chat.send_message_stream.return_value = [make_mock_chunk(text="Done")]

    with (
        patch("vimini.agent.review.get_client", return_value=mock_client),
        patch("vimini.agent.review._execute_review_stream") as mock_exec,
        patch("vimini.agent.review.temporary_git_worktree") as mock_wt,
    ):
        mock_wt.return_value.__enter__.return_value = "/repo"
        # Test reading from agent_config (45)
        session._handle_interactive_review("req_mt", {"prompt": "p"}, "c1")
        assert mock_exec.call_args[1]["max_turns"] == 45

        # Test reading review_max_turns from agent_config (55)
        session_review_cfg = ReviewSession(
            "req_rcfg",
            MagicMock(),
            agent_config={"review_max_turns": 55},
        )
        session_review_cfg.send_response = MagicMock()
        session_review_cfg._handle_interactive_review("req_rcfg", {"prompt": "p"}, "c1")
        assert mock_exec.call_args[1]["max_turns"] == 55

        # Test override via params (60)
        session._handle_interactive_review(
            "req_mt", {"prompt": "p", "max_turns": 60}, "c1"
        )
        assert mock_exec.call_args[1]["max_turns"] == 60

        # Test fallback to DEFAULT_MAX_TURNS if invalid
        session._handle_interactive_review(
            "req_mt", {"prompt": "p", "max_turns": "invalid"}, "c1"
        )
        assert mock_exec.call_args[1]["max_turns"] == DEFAULT_MAX_TURNS

        session._handle_interactive_review(
            "req_mt", {"prompt": "p", "max_turns": -5}, "c1"
        )
        assert mock_exec.call_args[1]["max_turns"] == DEFAULT_MAX_TURNS
