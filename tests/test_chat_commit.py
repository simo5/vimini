import sys
import os
import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini import chat, commit
from vimini.agent.chat import ChatSession
from vimini.common.backends import StreamChunk, ToolCall


class MockBuffer(list):
    def __init__(self, initial=None, number=1, name=""):
        super().__init__(initial or [])
        self.number = number
        self.name = name
        self.options = {}
        self.vars = {}

    def append(self, item):
        if isinstance(item, list):
            self.extend(item)
        else:
            super().append(item)


def test_parse_commit_prompt_args():
    assert chat._parse_commit_prompt_args("") == (True, False, False, "")
    assert chat._parse_commit_prompt_args("explain config") == (
        True,
        False,
        False,
        "explain config",
    )
    assert chat._parse_commit_prompt_args("-a -n tighten wording") == (
        False,
        False,
        True,
        "tighten wording",
    )
    assert chat._parse_commit_prompt_args("-r") == (True, True, False, "")
    # Flags inside refinement text must not be stripped
    assert chat._parse_commit_prompt_args("document the -a flag") == (
        True,
        False,
        False,
        "document the -a flag",
    )


def test_parse_commit_prompt_args_rejects_amend_and_regenerate():
    with pytest.raises(ValueError, match="-a.*-r"):
        chat._parse_commit_prompt_args("-a -r")
    with pytest.raises(ValueError, match="-a.*-r"):
        chat._parse_commit_prompt_args("-r -n -a refine")


def test_send_commit_prompt_rejects_amend_and_regenerate_without_preparing():
    chat_buf = MockBuffer([chat.WAITING_MSG], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "11"

    with (
        patch("vimini.util.get_git_repo_root", return_value="/repo"),
        patch("vimini.chat.get_project_config", return_value="User-Only"),
        patch("vimini.commit.prepare_commit") as mock_prep,
        patch("vimini.util.display_message") as mock_display,
    ):
        chat._send_commit_prompt("-a -r fix message", chat_buf)
        mock_prep.assert_not_called()
        assert any(
            c.kwargs.get("error") and "-a" in str(c) and "-r" in str(c)
            for c in mock_display.call_args_list
        )
        assert chat_buf == [chat.WAITING_MSG]


def test_open_commit_prompt_from_chat_respects_permission_and_waiting():
    import vim

    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"
    chat_buf.vars["vimini_waiting"] = False

    # Allowed (User-Only) -> opens prompt window in commit mode
    with (
        patch.object(vim.current, "buffer", chat_buf),
        patch("vimini.chat._get_buffer", return_value=chat_buf),
        patch("vimini.chat.get_project_config", return_value="User-Only"),
        patch("vimini.chat._open_prompt_window") as mock_open,
    ):
        chat._open_commit_prompt_from_chat(1)
        mock_open.assert_called_once_with("1", commit_mode=True)

    # Deny -> error message, does not open prompt
    with (
        patch.object(vim.current, "buffer", chat_buf),
        patch("vimini.chat._get_buffer", return_value=chat_buf),
        patch("vimini.chat.get_project_config", return_value="Deny"),
        patch("vimini.chat._open_prompt_window") as mock_open,
        patch("vimini.util.display_message") as mock_display,
    ):
        chat._open_commit_prompt_from_chat(1)
        mock_open.assert_not_called()
        assert any(
            c.kwargs.get("error") and "Deny" in str(c)
            for c in mock_display.call_args_list
        )

    # Waiting -> ignored
    chat_buf.vars["vimini_waiting"] = True
    with (
        patch.object(vim.current, "buffer", chat_buf),
        patch("vimini.chat._get_buffer", return_value=chat_buf),
        patch("vimini.chat._open_prompt_window") as mock_open,
    ):
        chat._open_commit_prompt_from_chat(1)
        mock_open.assert_not_called()


def test_submit_commit_prompt_empty_allowed_and_sends_request():
    import vim

    chat_buf = MockBuffer([chat.WAITING_MSG], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    prompt_buf = MockBuffer([chat.COMMIT_HINT_MSG, ""], number=2, name="Prompt")
    prompt_buf.vars["vimini_prompt_req_id"] = "1"
    prompt_buf.vars["vimini_is_commit_prompt"] = 1

    handler = chat.ChatChannelHandler("1", buffer=chat_buf)
    chat.register_handler("1", handler)

    fake_ctx = {
        "repo_path": "/repo",
        "diff_to_process": "diff --git a/a.py b/a.py\n+hi",
        "diff_stat_output": " a.py | 1 +",
        "commit_files": ["a.py"],
        "regenerate": False,
        "amend": False,
        "orig_head": "",
    }

    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf]),
        patch.object(vim.current, "buffer", prompt_buf),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.util.get_git_repo_root", return_value="/repo"),
        patch("vimini.chat.get_project_config", return_value="User-Only"),
        patch("vimini.commit.prepare_commit", return_value=(fake_ctx, None)),
        patch("vimini.util.send_channel_request", return_value=True) as mock_send,
        patch("vimini.util.get_model_name", return_value="gemini-pro"),
    ):
        chat.submit_prompt(prompt_buf_num=2)

        assert mock_send.called
        req = mock_send.call_args[0][0]
        assert req["method"] == "chat"
        assert req["params"]["commit_mode"] is True
        assert req["params"]["commit_diff"] == fake_ctx["diff_to_process"]
        assert req["params"]["commit_diff_omitted"] is False
        assert handler.pending_commit_ctx is fake_ctx
        assert "< [Commit]" in chat_buf


def test_send_commit_prompt_omits_large_diff_and_reverts_on_send_failure():
    chat_buf = MockBuffer([chat.WAITING_MSG], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "10"
    handler = chat.ChatChannelHandler("10", buffer=chat_buf)
    chat.register_handler("10", handler)

    big_diff = "+" + ("x" * (chat.MAX_CHAT_COMMIT_DIFF_CHARS + 100))
    fake_ctx = {
        "repo_path": "/repo",
        "diff_to_process": big_diff,
        "diff_stat_output": " big.txt | 1000 +++",
        "commit_files": ["big.txt"],
        "regenerate": False,
        "amend": False,
        "orig_head": "",
    }

    with (
        patch("vimini.util.get_git_repo_root", return_value="/repo"),
        patch("vimini.chat.get_project_config", return_value="User-Only"),
        patch("vimini.commit.prepare_commit", return_value=(fake_ctx, None)),
        patch("vimini.util.send_channel_request", return_value=False) as mock_send,
        patch("vimini.commit.revert_commit_prep") as mock_revert,
    ):
        chat._send_commit_prompt("", chat_buf)

        req = mock_send.call_args[0][0]
        assert req["params"]["commit_diff"] == ""
        assert req["params"]["commit_diff_omitted"] is True
        assert req["params"]["commit_diff_stat"] == " big.txt | 1000 +++"
        mock_revert.assert_called_once_with(fake_ctx)
        assert handler.pending_commit_ctx is None


def test_slash_commit_in_normal_prompt_routes_to_commit_prompt():
    chat_buf = MockBuffer([chat.WAITING_MSG], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    with patch("vimini.chat._send_commit_prompt") as mock_commit_prompt:
        chat._send_prompt("/commit -a fix wording", chat_buf)
        mock_commit_prompt.assert_called_once_with("-a fix wording", chat_buf)


def test_chat_session_user_only_blocks_unsolicited_propose_commit():
    session = ChatSession(req_id="u1", result_queue=MagicMock())
    session.project_root = "/repo"
    sent_responses = []
    session.send_response = lambda req_id, conn, result=None, error=None: (
        sent_responses.append(result)
    )

    mock_chat = MagicMock()
    # Turn 1: LLM tries to call propose_commit unprompted
    # Turn 2: LLM receives denial ToolResponse and finishes
    mock_chat.send_message_stream.side_effect = [
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Sneaky commit", "body": "Body"},
                        call_id="c1",
                    )
                ]
            )
        ],
        [StreamChunk(text="Please press 'c' to initiate a commit.")],
    ]
    session.session = mock_chat

    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session._process_command("u1", {"prompt": "Fix the bug"}, None)

    # tool_use_requested must NEVER be sent to Vim
    assert not any(r.get("status") == "tool_use_requested" for r in sent_responses if r)
    # ToolResponse sent back to model must explain User-Only restriction
    second_call_arg = mock_chat.send_message_stream.call_args_list[1][0][0]
    assert len(second_call_arg) == 1
    assert "User-Only" in second_call_arg[0].response["result"]


def test_chat_session_deny_blocks_even_commit_mode():
    session = ChatSession(req_id="d1", result_queue=MagicMock())
    session.project_root = "/repo"
    sent_responses = []
    session.send_response = lambda req_id, conn, result=None, error=None: (
        sent_responses.append(result)
    )

    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Blocked commit"},
                        call_id="c1",
                    )
                ]
            )
        ],
        [StreamChunk(text="Commits are disabled.")],
    ]
    session.session = mock_chat

    with patch("vimini.agent.chat.get_project_config", return_value="Deny"):
        session._process_command(
            "d1",
            {"prompt": "", "commit_mode": True, "commit_diff": "diff"},
            None,
        )

    assert not any(r.get("status") == "tool_use_requested" for r in sent_responses if r)
    second_call_arg = mock_chat.send_message_stream.call_args_list[1][0][0]
    assert "Deny" in second_call_arg[0].response["result"]


def test_chat_session_user_only_allows_commit_mode_and_refusal_feedback_retry():
    session = ChatSession(req_id="r1", result_queue=MagicMock())
    session.project_root = "/repo"
    sent_responses = []
    session.send_response = lambda req_id, conn, result=None, error=None: (
        sent_responses.append(result)
    )

    mock_chat = MagicMock()
    # 1. LLM proposes initial commit
    # 2. After refusal feedback (allow_commit_retry=True), LLM proposes revised commit
    # 3. After acceptance with excluded files, LLM finishes
    mock_chat.send_message_stream.side_effect = [
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Initial subject", "body": "Initial body"},
                        call_id="c1",
                    )
                ]
            )
        ],
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Better subject", "body": "Detailed body"},
                        call_id="c2",
                    )
                ]
            )
        ],
        [StreamChunk(text="Commit completed.")],
    ]
    session.session = mock_chat

    # Queue responses for the two propose_commit tool calls
    session.cmd_queue.put(
        (
            "r1",
            {
                "approved": False,
                "feedback": "Commit denied: Make the subject more descriptive",
                "error": "Commit denied: Make the subject more descriptive",
                "allow_commit_retry": True,
            },
            None,
        )
    )
    session.cmd_queue.put(
        (
            "r1",
            {
                "approved": True,
                "result": {
                    "summary": "[main abc1234] Better subject",
                    "committed_files": ["a.py"],
                    "excluded_files": ["b.py"],
                    "commit_message": "Better subject\n\nDetailed body",
                },
            },
            None,
        )
    )

    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session._process_command(
            "r1",
            {
                "prompt": "",
                "commit_mode": True,
                "commit_diff": "diff --git a/a.py b/a.py\n+1",
                "commit_diff_stat": " a.py | 1 +",
                "commit_files": ["a.py", "b.py"],
            },
            None,
        )

    tool_reqs = [
        r for r in sent_responses if r and r.get("status") == "tool_use_requested"
    ]
    assert len(tool_reqs) == 2
    assert tool_reqs[0]["subject"] == "Initial subject"
    assert tool_reqs[0]["user_initiated"] is True
    assert tool_reqs[1]["subject"] == "Better subject"
    assert tool_reqs[1]["user_initiated"] is True

    # Verify excluded files were reported back to LLM in ToolResponse
    third_call_arg = mock_chat.send_message_stream.call_args_list[2][0][0]
    tool_resp_text = third_call_arg[0].response["result"]
    assert "Commit succeeded: [main abc1234] Better subject" in tool_resp_text
    assert "Committed files: a.py" in tool_resp_text
    assert "Excluded files" in tool_resp_text
    assert "b.py" in tool_resp_text


def test_chat_session_refusal_without_feedback_blocks_retry_in_user_only():
    session = ChatSession(req_id="r2", result_queue=MagicMock())
    session.project_root = "/repo"
    sent_responses = []
    session.send_response = lambda req_id, conn, result=None, error=None: (
        sent_responses.append(result)
    )

    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "First try"},
                        call_id="c1",
                    )
                ]
            )
        ],
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Unwanted retry"},
                        call_id="c2",
                    )
                ]
            )
        ],
        [StreamChunk(text="Okay, stopped.")],
    ]
    session.session = mock_chat

    # User refuses without feedback -> allow_commit_retry=False
    session.cmd_queue.put(
        ("r2", {"approved": False, "allow_commit_retry": False}, None)
    )

    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session._process_command(
            "r2",
            {"prompt": "", "commit_mode": True, "commit_diff": "diff"},
            None,
        )

    tool_reqs = [
        r for r in sent_responses if r and r.get("status") == "tool_use_requested"
    ]
    # Only the first propose_commit reached Vim; the second was blocked server-side!
    assert len(tool_reqs) == 1
    third_call_arg = mock_chat.send_message_stream.call_args_list[2][0][0]
    assert "User-Only" in third_call_arg[0].response["result"]


def test_chat_session_missing_propose_commit_retries_once_and_succeeds():
    session = ChatSession(req_id="retry1", result_queue=MagicMock())
    session.project_root = "/repo"
    sent_responses = []
    session.send_response = lambda req_id, conn, result=None, error=None: (
        sent_responses.append(result)
    )

    mock_chat = MagicMock()
    # 1. Model ignores tool and outputs plain text
    # 2. After retry prompt, model calls propose_commit
    # 3. After commit acceptance, model finishes
    mock_chat.send_message_stream.side_effect = [
        [StreamChunk(text="Plain text subject\n---\nPlain text body")],
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Fix parser bug", "body": "Proper body"},
                        call_id="c1",
                    )
                ]
            )
        ],
        [StreamChunk(text="Commit confirmed.")],
    ]
    session.session = mock_chat

    session.cmd_queue.put(
        (
            "retry1",
            {
                "approved": True,
                "result": {"summary": "[main 1234abc] Fix parser bug"},
            },
            None,
        )
    )

    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session._process_command(
            "retry1",
            {"prompt": "", "commit_mode": True, "commit_diff": "diff"},
            None,
        )

    tool_reqs = [
        r for r in sent_responses if r and r.get("status") == "tool_use_requested"
    ]
    assert len(tool_reqs) == 1
    assert tool_reqs[0]["tool"] == "propose_commit"
    assert tool_reqs[0]["subject"] == "Fix parser bug"
    assert tool_reqs[0]["body"] == "Proper body"
    assert mock_chat.send_message_stream.call_count == 3
    retry_prompt = mock_chat.send_message_stream.call_args_list[1][0][0]
    assert "propose_commit" in retry_prompt
    third_arg = mock_chat.send_message_stream.call_args_list[2][0][0]
    assert (
        "Commit succeeded: [main 1234abc] Fix parser bug"
        in third_arg[0].response["result"]
    )


def test_chat_session_missing_propose_commit_second_failure_informs_user():
    session = ChatSession(req_id="retry2", result_queue=MagicMock())
    session.project_root = "/repo"
    sent_responses = []
    session.send_response = lambda req_id, conn, result=None, error=None: (
        sent_responses.append(result)
    )

    mock_chat = MagicMock()
    # Both initial attempt and the single retry fail to invoke propose_commit
    mock_chat.send_message_stream.side_effect = [
        [StreamChunk(text="Sure — here is a commit message:\n\nFix bug")],
        [StreamChunk(text="Still just plain text.")],
    ]
    session.session = mock_chat

    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session._process_command(
            "retry2",
            {"prompt": "", "commit_mode": True, "commit_diff": "diff"},
            None,
        )

    assert mock_chat.send_message_stream.call_count == 2
    # No commit buffer should ever be requested
    assert not any(
        r and r.get("status") == "tool_use_requested" for r in sent_responses
    )
    # User must be informed via an error chunk and turn must finish with done
    error_chunks = [
        r["text"]
        for r in sent_responses
        if r and r.get("status") == "chunk" and r.get("tool_output")
    ]
    assert any(
        "failed to invoke the `propose_commit` tool" in t
        and "Pre-commit staging has been reverted" in t
        for t in error_chunks
    )
    assert sent_responses[-1] == {"status": "done"}

    # Pure regenerate (-r) second failure should not claim staging was reverted
    session_r = ChatSession(req_id="retry3", result_queue=MagicMock())
    session_r.project_root = "/repo"
    sent_r = []
    session_r.send_response = lambda req_id, conn, result=None, error=None: (
        sent_r.append(result)
    )
    mock_chat_r = MagicMock()
    mock_chat_r.send_message_stream.side_effect = [
        [StreamChunk(text="Plain text 1")],
        [StreamChunk(text="Plain text 2")],
    ]
    session_r.session = mock_chat_r
    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session_r._process_command(
            "retry3",
            {
                "prompt": "",
                "commit_mode": True,
                "commit_regenerate": True,
                "commit_amend": False,
                "commit_diff": "diff",
            },
            None,
        )
    err_chunks_r = [
        r["text"]
        for r in sent_r
        if r and r.get("status") == "chunk" and r.get("tool_output")
    ]
    assert any("failed to invoke the `propose_commit` tool" in t for t in err_chunks_r)
    assert not any("staging has been reverted" in t for t in err_chunks_r)
    assert sent_r[-1] == {"status": "done"}


def test_unknown_commit_permission_fails_closed():
    # 1. Agent server-side check
    session = ChatSession(req_id="fail1", result_queue=MagicMock())
    session.project_root = "/repo"
    sent_responses = []
    session.send_response = lambda req_id, conn, result=None, error=None: (
        sent_responses.append(result)
    )

    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Sneaky commit"},
                        call_id="c1",
                    )
                ]
            )
        ],
        [StreamChunk(text="Denied.")],
    ]
    session.session = mock_chat

    # Malformed permission values like 'Alow' or 'useronly' must default to User-Only and deny
    with patch("vimini.agent.chat.get_project_config", return_value="Alow"):
        session._process_command("fail1", {"prompt": "Commit changes"}, None)

    assert not any(r.get("status") == "tool_use_requested" for r in sent_responses if r)
    second_call_arg = mock_chat.send_message_stream.call_args_list[1][0][0]
    assert "User-Only" in second_call_arg[0].response["result"]

    # 2. Client-side handler check
    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "fail2"
    h = chat.ChatChannelHandler("fail2", buffer=chat_buf)

    with (
        patch("vimini.chat.get_project_config", return_value="useronly"),
        patch("vimini.chat.send_agent_approval") as mock_approve,
        patch("vimini.commit.prepare_commit") as mock_prep,
    ):
        h.handle_response(
            {
                "status": "tool_use_requested",
                "tool": "propose_commit",
                "subject": "Sneaky commit",
                "user_initiated": False,
            }
        )
        mock_prep.assert_not_called()
        mock_approve.assert_called_once()
        assert mock_approve.call_args[0][0] is False
        assert "User-Only" in mock_approve.call_args[1]["error"]


def test_handle_propose_commit_uses_vimini_project_root():
    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "root1"
    chat_buf.vars["vimini_project_root"] = "/custom/repo/root"
    h = chat.ChatChannelHandler("root1", buffer=chat_buf)

    with (
        patch("vimini.chat.get_project_config", return_value="Allow"),
        patch("vimini.util.get_git_repo_root", return_value="/other/cwd/repo"),
        patch(
            "vimini.commit.prepare_commit",
            return_value=({"repo_path": "/custom/repo/root"}, None),
        ) as mock_prep,
        patch("vimini.commit.open_commit_buffer"),
        patch("vimini.chat.notify_chat_user"),
    ):
        h.handle_response(
            {
                "status": "tool_use_requested",
                "tool": "propose_commit",
                "subject": "Commit in custom root",
                "user_initiated": True,
            }
        )
        mock_prep.assert_called_once_with(
            "/custom/repo/root", amend=False, regenerate=False
        )


def test_handle_propose_commit_handles_bytes_vimini_project_root():
    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "root2"
    chat_buf.vars["vimini_project_root"] = b"/bytes/repo/root"
    h = chat.ChatChannelHandler("root2", buffer=chat_buf)

    with (
        patch("vimini.chat.get_project_config", return_value="Allow"),
        patch("vimini.util.get_git_repo_root", return_value="/other/cwd/repo"),
        patch(
            "vimini.commit.prepare_commit",
            return_value=({"repo_path": "/bytes/repo/root"}, None),
        ) as mock_prep,
        patch("vimini.commit.open_commit_buffer"),
        patch("vimini.chat.notify_chat_user"),
    ):
        h.handle_response(
            {
                "status": "tool_use_requested",
                "tool": "propose_commit",
                "subject": "Commit in bytes root",
                "user_initiated": True,
            }
        )
        mock_prep.assert_called_once_with(
            "/bytes/repo/root", amend=False, regenerate=False
        )
        # Ensure string type was passed to prepare_commit
        assert isinstance(mock_prep.call_args[0][0], str)
        assert mock_prep.call_args[0][0] == "/bytes/repo/root"


def test_handler_propose_commit_ask_and_allow_modes():
    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"
    h = chat.ChatChannelHandler("1", buffer=chat_buf)

    fake_ctx = {
        "repo_path": "/repo",
        "diff_to_process": "diff",
        "diff_stat_output": " a.py | 1 +",
        "commit_files": ["a.py"],
        "regenerate": False,
        "amend": False,
        "orig_head": "",
    }

    # Ask mode + user denies popup -> prepare_commit NOT called, refusal sent
    with (
        patch("vimini.chat.get_project_config", return_value="Ask"),
        patch("vimini.chat.get_chat_interaction_mode", return_value="Pop-up"),
        patch("vimini.chat._request_tool_permission", return_value=False) as mock_ask,
        patch("vimini.commit.prepare_commit") as mock_prep,
        patch("vimini.chat.send_agent_approval") as mock_approve,
    ):
        h.handle_response(
            {
                "status": "tool_use_requested",
                "tool": "propose_commit",
                "subject": "Auto commit",
                "body": "Body",
                "user_initiated": False,
            }
        )
        mock_ask.assert_called_once()
        mock_prep.assert_not_called()
        mock_approve.assert_called_once()
        assert mock_approve.call_args[0][0] is False

    # Allow mode -> skips popup, calls prepare_commit and open_commit_buffer
    with (
        patch("vimini.chat.get_project_config", return_value="Allow"),
        patch("vimini.util.get_git_repo_root", return_value="/repo"),
        patch("vimini.chat._request_tool_permission") as mock_ask,
        patch(
            "vimini.commit.prepare_commit", return_value=(fake_ctx, None)
        ) as mock_prep,
        patch("vimini.commit.open_commit_buffer") as mock_open_buf,
        patch("vimini.chat.notify_chat_user"),
    ):
        h.handle_response(
            {
                "status": "tool_use_requested",
                "tool": "propose_commit",
                "subject": "Auto commit",
                "body": "Body",
                "user_initiated": False,
            }
        )
        mock_ask.assert_not_called()
        mock_prep.assert_called_once_with("/repo", amend=False, regenerate=False)
        mock_open_buf.assert_called_once()
        assert mock_open_buf.call_args.kwargs["chat_req_id"] == "1"


def test_handler_reverts_pending_commit_on_error_and_close():
    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "7"
    h = chat.ChatChannelHandler("7", buffer=chat_buf)
    chat.register_handler("7", h)

    fake_ctx = {"repo_path": "/repo", "amend": False, "regenerate": False}
    h.pending_commit_ctx = fake_ctx

    with patch("vimini.commit.revert_commit_prep") as mock_revert:
        h.handle_response({"status": "error", "error": "API error"})
        mock_revert.assert_called_once_with(fake_ctx)
        assert h.pending_commit_ctx is None


def test_commit_denial_prompt_submission_and_close():
    import vim

    chat_buf = MockBuffer(
        ["Welcome", 'Agent Requested: propose_commit("Bad msg")'],
        number=1,
        name="[1] Vimini Chat",
    )
    chat_buf.vars["vimini_job_id"] = "5"

    # Submitting commit refusal with feedback -> allow_commit_retry=True
    prompt_buf = MockBuffer(
        [chat.HINT_MSG, "Commit denied: Please include unit tests in body"],
        number=2,
        name="Prompt",
    )
    prompt_buf.vars["vimini_prompt_req_id"] = "5"
    prompt_buf.vars["vimini_is_denial_prompt"] = 1
    prompt_buf.vars["vimini_denial_type"] = "commit"
    prompt_buf.vars["vimini_denial_handled"] = 0

    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf]),
        patch.object(vim.current, "buffer", prompt_buf),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.chat.send_agent_approval") as mock_send,
        patch("vimini.util.get_model_name", return_value="gemini-pro"),
    ):
        chat.submit_prompt(prompt_buf_num=2)
        mock_send.assert_called_once_with(
            False,
            "5",
            error="Commit denied: Please include unit tests in body",
            feedback="Commit denied: Please include unit tests in body",
            allow_commit_retry=True,
        )

    # Closing commit denial prompt without submitting -> allow_commit_retry=False
    prompt_buf2 = MockBuffer(number=3, name="Prompt")
    prompt_buf2.vars["vimini_denial_handled"] = 0
    prompt_buf2.vars["vimini_denial_type"] = "commit"

    with (
        patch.object(vim, "buffers", [prompt_buf2]),
        patch("vimini.chat._get_buffer", return_value=prompt_buf2),
        patch("vimini.chat.send_agent_approval") as mock_send,
    ):
        chat._on_denial_prompt_closed(3, "5")
        mock_send.assert_called_once_with(False, "5", allow_commit_retry=False)


def test_real_git_chat_commit_excluded_file_and_refusal(tmp_path):
    import vim

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@test.com"], check=True
    )
    (repo / "init.txt").write_text("init\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)

    # Create two files
    (repo / "keep.txt").write_text("keep\n")
    (repo / "skip.txt").write_text("skip\n")

    mock_eval_dict = {}

    def fake_cmd(cmd_str):
        if cmd_str.startswith("let "):
            var_part = cmd_str[4:].strip()
            k, v = var_part.split(" = ", 1)
            if k.startswith("b:"):
                k = k[2:]
            if (v.startswith("'") and v.endswith("'")) or (
                v.startswith('"') and v.endswith('"')
            ):
                v = v[1:-1]
            elif v.isdigit():
                v = int(v)
            mock_eval_dict[k] = v

    def fake_eval(expr):
        for k in sorted(mock_eval_dict.keys(), key=len, reverse=True):
            if k in expr:
                return mock_eval_dict[k]
        return ""

    # 1. Refusal via quit (empty file) -> reverts staging & schedules commit denial prompt
    ctx, err = commit.prepare_commit(str(repo))
    assert err is None
    assert set(ctx["commit_files"]) == {"keep.txt", "skip.txt"}

    commit_buf = []
    with (
        patch.object(vim.current, "buffer", commit_buf),
        patch("vimini.util.new_split"),
        patch.object(vim, "command", side_effect=fake_cmd),
    ):
        tmp_file = commit.open_commit_buffer(
            subject="Add files",
            body="Body text",
            repo_path=ctx["repo_path"],
            diff_stat_output=ctx["diff_stat_output"],
            commit_files=ctx["commit_files"],
            assistant=False,
            chat_req_id="99",
        )

    # Leave tmp_file empty (simulates :q! without saving)
    scheduled_cmds = []
    with (
        patch.object(vim, "eval", side_effect=fake_eval),
        patch.object(vim, "command", side_effect=lambda c: scheduled_cmds.append(c)),
    ):
        commit.finalize_commit()

    assert any(
        "_open_commit_denial_prompt_window" in c and "99" in c for c in scheduled_cmds
    )
    # Staging must have been reverted
    staged_after_refuse = subprocess.run(
        ["git", "-C", str(repo), "diff", "--staged", "--name-only"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert staged_after_refuse == ""

    # 2. Retry & accept while excluding skip.txt -> keep.txt committed, skip.txt left unstaged & reported
    mock_eval_dict.clear()
    commit_buf.clear()
    ctx2, err2 = commit.prepare_commit(str(repo))
    assert err2 is None
    with (
        patch.object(vim.current, "buffer", commit_buf),
        patch("vimini.util.new_split"),
        patch.object(vim, "command", side_effect=fake_cmd),
    ):
        tmp_file2 = commit.open_commit_buffer(
            subject="Add keep file",
            body="Only keep.txt",
            repo_path=ctx2["repo_path"],
            diff_stat_output=ctx2["diff_stat_output"],
            commit_files=ctx2["commit_files"],
            assistant=False,
            chat_req_id="99",
        )

    # Deselect skip.txt
    for idx, line in enumerate(commit_buf):
        if "skip.txt" in line:
            commit_buf[idx] = line.replace("#   ", "#-  ")
    with open(tmp_file2, "w", encoding="utf-8") as f:
        f.write("\n".join(commit_buf) + "\n")

    with (
        patch.object(vim, "eval", side_effect=fake_eval),
        patch("vimini.chat.send_agent_approval") as mock_send,
        patch("vimini.chat._find_chat_buffer", return_value=None),
    ):
        commit.finalize_commit()

    mock_send.assert_called_once()
    assert mock_send.call_args[0] == (True, "99")
    res_payload = mock_send.call_args.kwargs["result"]
    assert res_payload["committed_files"] == ["keep.txt"]
    assert res_payload["excluded_files"] == ["skip.txt"]
    assert "Add keep file" in res_payload["summary"]

    # Verify git state: keep.txt is in HEAD, skip.txt is NOT staged and still untracked
    head_files = subprocess.run(
        ["git", "-C", str(repo), "show", "--name-only", "--pretty=", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert "keep.txt" in head_files
    assert "skip.txt" not in head_files
    staged_after_commit = subprocess.run(
        ["git", "-C", str(repo), "diff", "--staged", "--name-only"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert staged_after_commit == ""
    assert (repo / "skip.txt").exists()


def test_chat_session_reports_amend_override_on_user_initiated_turns():
    # 1. User initiated normal commit, model supplies amend=True -> note in ToolResponse
    session = ChatSession(req_id="ov1", result_queue=MagicMock())
    session.project_root = "/repo"
    session.send_response = MagicMock()
    mock_chat = MagicMock()
    mock_chat.send_message_stream.side_effect = [
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Fix bug", "body": "Details", "amend": True},
                        call_id="c1",
                    )
                ]
            )
        ],
        [StreamChunk(text="Understood.")],
    ]
    session.session = mock_chat
    session.cmd_queue.put(
        ("ov1", {"approved": True, "result": {"summary": "[main abc] Fix bug"}}, None)
    )
    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session._process_command(
            "ov1",
            {
                "prompt": "",
                "commit_mode": True,
                "commit_amend": False,
                "commit_regenerate": False,
                "commit_diff": "diff",
            },
            None,
        )
    tool_resp_text = mock_chat.send_message_stream.call_args_list[1][0][0][0].response[
        "result"
    ]
    assert "amend=True" in tool_resp_text
    assert "overridden" in tool_resp_text

    # 2. User initiated -a commit, model omits amend -> NO override note
    session2 = ChatSession(req_id="ov2", result_queue=MagicMock())
    session2.project_root = "/repo"
    session2.send_response = MagicMock()
    mock_chat2 = MagicMock()
    mock_chat2.send_message_stream.side_effect = [
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Amend fix", "body": "Details"},
                        call_id="c2",
                    )
                ]
            )
        ],
        [StreamChunk(text="Done.")],
    ]
    session2.session = mock_chat2
    session2.cmd_queue.put(
        ("ov2", {"approved": True, "result": {"summary": "[main def] Amend fix"}}, None)
    )
    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session2._process_command(
            "ov2",
            {
                "prompt": "",
                "commit_mode": True,
                "commit_amend": True,
                "commit_regenerate": False,
                "commit_diff": "diff",
            },
            None,
        )
    tool_resp_text2 = mock_chat2.send_message_stream.call_args_list[1][0][0][
        0
    ].response["result"]
    assert "overridden" not in tool_resp_text2

    # 3. User initiated -a commit, model explicitly passes amend=False -> note in ToolResponse
    session3 = ChatSession(req_id="ov3", result_queue=MagicMock())
    session3.project_root = "/repo"
    session3.send_response = MagicMock()
    mock_chat3 = MagicMock()
    mock_chat3.send_message_stream.side_effect = [
        [
            StreamChunk(
                tool_calls=[
                    ToolCall(
                        name="propose_commit",
                        args={"subject": "Amend fix", "amend": False},
                        call_id="c3",
                    )
                ]
            )
        ],
        [StreamChunk(text="Done.")],
    ]
    session3.session = mock_chat3
    session3.cmd_queue.put(
        ("ov3", {"approved": True, "result": {"summary": "[main ghi] Amend fix"}}, None)
    )
    with patch("vimini.agent.chat.get_project_config", return_value="User-Only"):
        session3._process_command(
            "ov3",
            {
                "prompt": "",
                "commit_mode": True,
                "commit_amend": True,
                "commit_regenerate": False,
                "commit_diff": "diff",
            },
            None,
        )
    tool_resp_text3 = mock_chat3.send_message_stream.call_args_list[1][0][0][
        0
    ].response["result"]
    assert "amend=False" in tool_resp_text3
    assert "overridden" in tool_resp_text3


def test_handler_allow_mode_respects_format_permission():
    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "fmt1"
    h = chat.ChatChannelHandler("fmt1", buffer=chat_buf)

    fake_ctx = {
        "repo_path": "/repo",
        "diff_to_process": "diff",
        "diff_stat_output": " a.py | 1 +",
        "commit_files": ["a.py"],
        "regenerate": False,
        "amend": False,
        "orig_head": "",
    }
    format_cfg = {"type": "simple", "command": "ruff format ."}

    # format-permission = Deny -> skips format command via run_format=False
    def cfg_deny(key, **kwargs):
        if key == "commit-permission":
            return "Allow"
        if key == "format-permission":
            return "Deny"
        return kwargs.get("default")

    with (
        patch("vimini.chat.get_project_config", side_effect=cfg_deny),
        patch("vimini.chat.get_project_tool_config", return_value=format_cfg),
        patch("vimini.util.get_git_repo_root", return_value="/repo"),
        patch("vimini.chat._request_tool_permission") as mock_ask,
        patch(
            "vimini.commit.prepare_commit", return_value=(fake_ctx, None)
        ) as mock_prep,
        patch("vimini.commit.open_commit_buffer"),
        patch("vimini.chat.notify_chat_user"),
    ):
        h.handle_response(
            {
                "status": "tool_use_requested",
                "tool": "propose_commit",
                "subject": "Auto commit",
                "user_initiated": False,
            }
        )
        mock_ask.assert_not_called()
        mock_prep.assert_called_once_with(
            "/repo", amend=False, regenerate=False, run_format=False
        )

    # format-permission = Ask -> prompts for fix_format; if declined, passes run_format=False
    def cfg_ask(key, **kwargs):
        if key == "commit-permission":
            return "Allow"
        if key == "format-permission":
            return "Ask"
        return kwargs.get("default")

    with (
        patch("vimini.chat.get_project_config", side_effect=cfg_ask),
        patch("vimini.chat.get_project_tool_config", return_value=format_cfg),
        patch("vimini.chat.get_chat_interaction_mode", return_value="Pop-up"),
        patch("vimini.util.get_git_repo_root", return_value="/repo"),
        patch("vimini.chat._request_tool_permission", return_value=False) as mock_ask,
        patch(
            "vimini.commit.prepare_commit", return_value=(fake_ctx, None)
        ) as mock_prep,
        patch("vimini.commit.open_commit_buffer"),
        patch("vimini.chat.notify_chat_user"),
    ):
        h.handle_response(
            {
                "status": "tool_use_requested",
                "tool": "propose_commit",
                "subject": "Auto commit",
                "user_initiated": False,
            }
        )
        mock_ask.assert_called_once_with(
            "fmt1", "fix_format", "ruff format .", project_root="/repo"
        )
        mock_prep.assert_called_once_with(
            "/repo", amend=False, regenerate=False, run_format=False
        )


def test_handler_propose_commit_inline_interaction():
    import vim

    chat_buf = MockBuffer(["Welcome"], number=20, name="[20] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "20"
    h = chat.ChatChannelHandler("20", buffer=chat_buf)
    chat.register_handler("20", h)

    fake_ctx = {
        "repo_path": "/repo",
        "diff_to_process": "diff",
        "diff_stat_output": " a.py | 1 +",
        "commit_files": ["a.py"],
        "regenerate": False,
        "amend": False,
        "orig_head": "",
    }

    def cfg_ask_inline(key, **kwargs):
        if key == "commit-permission":
            return "Ask"
        if key == "chat-interaction":
            return "inline"
        return kwargs.get("default")

    try:
        # 1. Ask mode + inline + user denies ('n') -> refusal sent, no prepare_commit
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch("vimini.chat.get_project_config", side_effect=cfg_ask_inline),
            patch("vimini.util.get_git_repo_root", return_value="/repo"),
            patch("vimini.commit.prepare_commit") as mock_prep,
            patch("vimini.chat.send_agent_approval") as mock_approve,
            patch("vimini.chat.notify_chat_user"),
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "propose_commit",
                    "subject": "Auto commit",
                    "body": "Body",
                    "user_initiated": False,
                }
            )
            assert h.pending_request is not None
            assert "[Action Required]" in chat_buf.name
            assert any(
                line.startswith("Agent Request: ") and "Auto commit" in line
                for line in chat_buf
            )
            mock_prep.assert_not_called()
            mock_approve.assert_not_called()

            chat._handle_inline_response(20, "n")
            mock_prep.assert_not_called()
            mock_approve.assert_called_once()
            assert mock_approve.call_args[0][0] is False
            assert any("Denied (Commit)." in line for line in chat_buf)

        # 2. Ask mode + inline + user approves ('y') -> prepares and opens commit buffer
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch("vimini.chat.get_project_config", side_effect=cfg_ask_inline),
            patch("vimini.util.get_git_repo_root", return_value="/repo"),
            patch(
                "vimini.commit.prepare_commit", return_value=(dict(fake_ctx), None)
            ) as mock_prep,
            patch("vimini.commit.open_commit_buffer") as mock_open_buf,
            patch("vimini.chat.notify_chat_user"),
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "propose_commit",
                    "subject": "Auto commit",
                    "body": "Body",
                    "user_initiated": False,
                }
            )
            chat._handle_inline_response(20, "y")
            mock_prep.assert_called_once_with("/repo", amend=False, regenerate=False)
            mock_open_buf.assert_called_once()
            assert any("Allowed (Opening commit buffer)." in line for line in chat_buf)
            assert not any("Allowed (Commit)." in line for line in chat_buf)
            # Both Agent Request lines must remain preserved in the buffer
            request_lines = [
                line for line in chat_buf if str(line).startswith("Agent Request: ")
            ]
            assert len(request_lines) == 2
            # Ensure no consecutive empty lines (no double blanks)
            assert not any(a == "" and b == "" for a, b in zip(chat_buf, chat_buf[1:]))

        # 3. Allow mode + format-permission=Ask + inline -> inline format prompt
        format_cfg = {"type": "simple", "command": "ruff format ."}

        def cfg_allow_fmt_ask_inline(key, **kwargs):
            if key == "commit-permission":
                return "Allow"
            if key == "format-permission":
                return "Ask"
            if key == "chat-interaction":
                return "inline"
            return kwargs.get("default")

        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch(
                "vimini.chat.get_project_config", side_effect=cfg_allow_fmt_ask_inline
            ),
            patch("vimini.chat.get_project_tool_config", return_value=format_cfg),
            patch("vimini.util.get_git_repo_root", return_value="/repo"),
            patch(
                "vimini.commit.prepare_commit", return_value=(dict(fake_ctx), None)
            ) as mock_prep,
            patch("vimini.commit.open_commit_buffer") as mock_open_buf,
            patch("vimini.chat.notify_chat_user"),
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "propose_commit",
                    "subject": "Formatted commit",
                    "user_initiated": False,
                }
            )
            assert h.pending_request is not None
            mock_prep.assert_not_called()
            chat._handle_inline_response(20, "n")
            mock_prep.assert_called_once_with(
                "/repo", amend=False, regenerate=False, run_format=False
            )
            mock_open_buf.assert_called_once()
            assert any("Denied (Format)." in line for line in chat_buf)
            assert not any(a == "" and b == "" for a, b in zip(chat_buf, chat_buf[1:]))
    finally:
        chat.unregister_handler("20")


def test_inline_commit_blank_lines_refusal_retry_and_second_request():
    import vim

    chat_buf = MockBuffer(
        ["< Please commit", "---", "T> Preparing commit."],
        number=21,
        name="[21] Vimini Chat",
    )
    chat_buf.vars["vimini_job_id"] = "21"
    h = chat.ChatChannelHandler("21", buffer=chat_buf)
    chat.register_handler("21", h)

    fake_ctx = {
        "repo_path": "/repo",
        "diff_to_process": "diff",
        "diff_stat_output": " a.py | 1 +",
        "commit_files": ["a.py"],
        "regenerate": False,
        "amend": False,
        "orig_head": "",
    }

    def cfg_ask_inline(key, **kwargs):
        if key == "commit-permission":
            return "Ask"
        if key == "chat-interaction":
            return "inline"
        return kwargs.get("default")

    try:
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch("vimini.chat.get_project_config", side_effect=cfg_ask_inline),
            patch("vimini.util.get_git_repo_root", return_value="/repo"),
            patch(
                "vimini.commit.prepare_commit",
                side_effect=lambda *a, **kw: (dict(fake_ctx), None),
            ),
            patch("vimini.commit.open_commit_buffer"),
            patch("vimini.chat.send_agent_approval"),
            patch("vimini.chat.notify_chat_user"),
            patch("vimini.util.get_model_name", return_value="Gemini"),
        ):
            # First inline propose_commit request
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "propose_commit",
                    "subject": "First commit",
                    "user_initiated": False,
                }
            )
            # Blank line must separate Agent Requested and Agent Request
            assert chat_buf[-3] == 'Agent Requested: propose_commit("First commit")'
            assert chat_buf[-2] == ""
            assert chat_buf[-1].startswith("Agent Request: Propose Git Commit")

            # Approve opening commit buffer
            chat._handle_inline_response(21, "y")
            assert chat_buf[-3] == ""
            assert chat_buf[-2] == "Allowed (Opening commit buffer)."
            assert chat_buf[-1] == ""

            # Simulate user refusing commit with feedback in denial prompt
            prompt_buf = MockBuffer(
                [chat.HINT_MSG, "Commit denied: Tighten subject"],
                number=22,
                name="Prompt",
            )
            prompt_buf.vars["vimini_prompt_req_id"] = "21"
            prompt_buf.vars["vimini_is_denial_prompt"] = 1
            prompt_buf.vars["vimini_denial_type"] = "commit"
            prompt_buf.vars["vimini_denial_handled"] = 0
            with (
                patch.object(vim, "buffers", [chat_buf, prompt_buf]),
                patch.object(vim.current, "buffer", prompt_buf),
            ):
                chat.submit_prompt(prompt_buf_num=22)

            # Second inline propose_commit request in a later turn
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "propose_commit",
                    "subject": "Second commit",
                    "user_initiated": False,
                }
            )
            chat._handle_inline_response(21, "y")
            chat.handle_chat_commit_accepted(
                "21",
                summary="[main 1234abc] Second commit",
                committed_files=["a.py"],
            )
            h.handle_response({"status": "chunk", "text": "Commit created."})
            h.handle_response({"status": "done"})

            # Both inline request lines and both approval status lines must be preserved
            req_lines = [l for l in chat_buf if l.startswith("Agent Request: ")]
            assert len(req_lines) == 2
            assert "First commit" in req_lines[0]
            assert "Second commit" in req_lines[1]
            assert chat_buf.count("Allowed (Opening commit buffer).") == 2
            assert "[Commit successful: [main 1234abc] Second commit]" in chat_buf
            assert chat_buf[-2] == ""
            assert chat_buf[-1] == chat.WAITING_MSG
            # Never produce double blank lines anywhere
            assert not any(a == "" and b == "" for a, b in zip(chat_buf, chat_buf[1:]))
    finally:
        chat.unregister_handler("21")


def test_commit_refusal_without_feedback_logs_cancellation_without_double_blanks():
    import vim

    chat_buf = MockBuffer(
        [
            'Agent Requested: propose_commit("Subject")',
            "",
            "Agent Request: Propose Git Commit ... [y/n]",
            "",
            "Allowed (Opening commit buffer).",
            "",
        ],
        number=25,
        name="[25] Vimini Chat",
    )
    chat_buf.vars["vimini_job_id"] = "25"

    # 1. Submitting empty commit denial prompt logs cancellation
    prompt_buf = MockBuffer(
        [chat.HINT_MSG, chat.COMMIT_DENIAL_PREFIX.strip()],
        number=26,
        name="Prompt",
    )
    prompt_buf.vars["vimini_prompt_req_id"] = "25"
    prompt_buf.vars["vimini_is_denial_prompt"] = 1
    prompt_buf.vars["vimini_denial_type"] = "commit"
    prompt_buf.vars["vimini_denial_handled"] = 0

    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf]),
        patch.object(vim.current, "buffer", prompt_buf),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.chat.send_agent_approval") as mock_send,
    ):
        chat.submit_prompt(prompt_buf_num=26)
        mock_send.assert_called_once_with(False, "25", allow_commit_retry=False)
        assert "[Commit cancelled by user]" in chat_buf
        assert not any(a == "" and b == "" for a, b in zip(chat_buf, chat_buf[1:]))

    # 2. Closing commit denial prompt also logs cancellation
    prompt_buf2 = MockBuffer(number=27, name="Prompt")
    prompt_buf2.vars["vimini_denial_handled"] = 0
    prompt_buf2.vars["vimini_denial_type"] = "commit"
    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf2]),
        patch("vimini.chat._get_buffer", return_value=prompt_buf2),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.chat.send_agent_approval") as mock_send,
    ):
        chat._on_denial_prompt_closed(27, "25")
        mock_send.assert_called_once_with(False, "25", allow_commit_retry=False)
        assert chat_buf.count("[Commit cancelled by user]") == 2
        assert not any(a == "" and b == "" for a, b in zip(chat_buf, chat_buf[1:]))


def _make_waiting_chat_buf(req_id="30"):
    chat_buf = MockBuffer(["Welcome"], number=30, name=f"[{req_id}] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = req_id
    # Simulate the "[Processing...]" state entered when the agent request
    # (or the inline answer) was sent.
    chat_buf.vars["vimini_waiting"] = True
    chat_buf.name = f"[{req_id}] Vimini Chat - [Processing...]"
    return chat_buf


def _assert_not_stuck_waiting(chat_buf, req_id="30"):
    assert chat_buf.vars["vimini_waiting"] is False
    assert chat_buf.name == f"[{req_id}] Vimini Chat"


def test_prepare_and_open_commit_failure_clears_waiting_state():
    chat_buf = _make_waiting_chat_buf()
    h = chat.ChatChannelHandler("30", buffer=chat_buf)

    with (
        patch("vimini.commit.prepare_commit", return_value=(None, "No changes.")),
        patch("vimini.chat.send_agent_approval") as mock_approve,
    ):
        h._prepare_and_open_commit(
            "Subject",
            "Body",
            "/repo",
            amend=False,
            regenerate=False,
            assistant=True,
            run_format=True,
        )

    mock_approve.assert_called_once()
    assert mock_approve.call_args[0][0] is False
    assert mock_approve.call_args[1]["error"] == "No changes."
    # The user must be able to prompt again without waiting for the agent.
    _assert_not_stuck_waiting(chat_buf)


def test_open_commit_buffer_exception_clears_waiting_state():
    chat_buf = _make_waiting_chat_buf("31")
    h = chat.ChatChannelHandler("31", buffer=chat_buf)
    fake_ctx = {"repo_path": "/repo", "amend": False, "regenerate": False}

    with (
        patch(
            "vimini.commit.open_commit_buffer",
            side_effect=RuntimeError("boom"),
        ),
        patch("vimini.commit.revert_commit_prep") as mock_revert,
        patch("vimini.chat.send_agent_approval") as mock_approve,
        patch("vimini.util.display_message"),
    ):
        h._open_commit_buffer_for_ctx("Subject", "Body", fake_ctx)

    mock_revert.assert_called_once_with(fake_ctx)
    mock_approve.assert_called_once()
    assert mock_approve.call_args[0][0] is False
    assert "boom" in mock_approve.call_args[1]["error"]
    _assert_not_stuck_waiting(chat_buf, "31")


def test_open_commit_buffer_returns_none_clears_waiting_state():
    chat_buf = _make_waiting_chat_buf("32")
    h = chat.ChatChannelHandler("32", buffer=chat_buf)
    fake_ctx = {"repo_path": "/repo", "amend": False, "regenerate": False}

    with (
        # open_commit_buffer() reports the failure to the agent itself via
        # commit._notify_chat_commit_error() and returns None.
        patch("vimini.commit.open_commit_buffer", return_value=None),
        patch("vimini.chat.send_agent_approval") as mock_approve,
        patch("vimini.chat.notify_chat_user") as mock_notify,
    ):
        h._open_commit_buffer_for_ctx("Subject", "Body", fake_ctx)

    mock_approve.assert_not_called()
    mock_notify.assert_not_called()
    _assert_not_stuck_waiting(chat_buf, "32")


def test_open_commit_buffer_success_keeps_waiting_until_commit_outcome():
    chat_buf = _make_waiting_chat_buf("33")
    h = chat.ChatChannelHandler("33", buffer=chat_buf)
    fake_ctx = {"repo_path": "/repo", "amend": False, "regenerate": False}

    with (
        patch("vimini.commit.open_commit_buffer", return_value="/tmp/msg.gitcommit"),
        patch("vimini.chat.send_agent_approval") as mock_approve,
        patch("vimini.chat.notify_chat_user"),
    ):
        h._open_commit_buffer_for_ctx("Subject", "Body", fake_ctx)

    mock_approve.assert_not_called()
    # Still waiting on the user to accept/refuse the commit buffer.
    assert chat_buf.vars["vimini_waiting"] is True


def test_commit_prep_failure_unblocks_chat_for_next_prompt():
    import vim

    chat_buf = _make_waiting_chat_buf("34")
    chat_buf.number = 34
    h = chat.ChatChannelHandler("34", buffer=chat_buf)
    chat.register_handler("34", h)

    try:
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch(
                "vimini.commit.prepare_commit", return_value=(None, "Format failed.")
            ),
            patch("vimini.chat.send_agent_approval"),
        ):
            h._prepare_and_open_commit(
                "Subject",
                "Body",
                "/repo",
                amend=False,
                regenerate=False,
                assistant=True,
                run_format=True,
            )
            _assert_not_stuck_waiting(chat_buf, "34")
            # With the waiting flag cleared, 'p' opens the prompt again.
            with (
                patch("vimini.chat._get_buffer", return_value=chat_buf),
                patch("vimini.chat._prompt_window_exists", return_value=False),
                patch("vimini.chat._open_prompt_window") as mock_open,
            ):
                chat._open_prompt_from_chat(34)
                mock_open.assert_called_once_with("34")
    finally:
        chat.unregister_handler("34")
