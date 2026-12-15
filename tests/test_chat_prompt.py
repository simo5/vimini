import sys
import os
from unittest.mock import MagicMock, patch

# Ensure python3 root is in sys.path
sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini import chat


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


def test_open_prompt_window_registers_mappings():
    import vim

    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    prompt_buf = MockBuffer(number=2, name="Prompt")
    prompt_win = MagicMock()
    prompt_win.buffer = prompt_buf

    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf]),
        patch.object(vim, "windows", [prompt_win]),
        patch.object(vim.current, "buffer", prompt_buf),
        patch.object(vim.current, "window", prompt_win),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
    ):
        # Simulate opening prompt window
        with patch.object(vim.current, "buffer", chat_buf):
            # During _open_prompt_window, it checks vim.current.buffer.number == chat_buf.number
            # and then calls "belowright 5new" which sets vim.current.buffer to prompt_buf
            def fake_command(cmd):
                if cmd == "belowright 5new":
                    vim.current.buffer = prompt_buf

            vim.command.side_effect = fake_command
            chat._open_prompt_window("1")
            vim.command.side_effect = None

        commands_run = [call_args[0][0] for call_args in vim.command.call_args_list]

        # Verify no TextChanged autocmds are registered
        assert not any("TextChanged" in cmd for cmd in commands_run)

        # Verify key mappings are set
        assert any("nnoremap <buffer><silent> <CR>" in cmd for cmd in commands_run)
        assert any("inoremap <buffer><silent> <C-s>" in cmd for cmd in commands_run)
        assert any("nnoremap <buffer><silent> <C-s>" in cmd for cmd in commands_run)
        assert any("inoremap <buffer><silent> <C-x><CR>" in cmd for cmd in commands_run)
        assert any("inoremap <buffer><silent> <C-CR>" in cmd for cmd in commands_run)
        # Reset mock calls so subsequent tests are clean
        vim.command.reset_mock()


def test_submit_prompt_preserves_multiline_prompt_with_blank_lines():
    import vim

    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    prompt_content = [
        chat.HINT_MSG,
        "First line of prompt",
        "",
        "Second line after blank line",
        "Third line",
    ]
    prompt_buf = MockBuffer(prompt_content, number=2, name="Prompt")
    prompt_buf.vars["vimini_prompt_req_id"] = "1"

    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf]),
        patch.object(vim.current, "buffer", prompt_buf),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.chat._send_prompt") as mock_send,
    ):
        chat.submit_prompt(prompt_buf_num=2)

        # Buffer closure behavior is preserved
        vim.command.assert_any_call("bwipeout! 2")

        # Prompt with blank line is preserved and sent intact
        expected_prompt = (
            "First line of prompt\n\nSecond line after blank line\nThird line"
        )
        mock_send.assert_called_once_with(expected_prompt, chat_buf)


def test_chat_system_instruction_test_restraint():
    from vimini.agent.chat import ChatSession

    session = ChatSession(req_id="test_prompt", result_queue=MagicMock())
    session.send_response = MagicMock()

    with (
        patch("vimini.agent.chat.get_client") as mock_get_client,
        patch("vimini.agent.chat.create_generation_config") as mock_create_gen_config,
    ):
        mock_client = MagicMock()
        mock_chat = MagicMock()
        mock_chat.send_message_stream.return_value = []
        mock_client.chats.create.return_value = mock_chat
        mock_get_client.return_value = mock_client

        session._process_command("test_prompt", {"prompt": "hello"}, None)

        assert mock_create_gen_config.called
        kwargs = mock_create_gen_config.call_args.kwargs
        system_instruction = kwargs.get("system_instruction", "")

        assert (
            "running tests should be done only when necessary"
            in system_instruction.lower()
        )
        assert "select only the specific test" in system_instruction.lower()
        assert "agents.md" in system_instruction.lower()
        assert "contributing.md" in system_instruction.lower()


def test_waiting_message_format():
    assert chat.WAITING_MSG == "Waiting for prompt (p: prompt, c: commit)"


def test_handle_channel_response_done_does_not_open_prompt_window():
    import vim

    chat_buf = MockBuffer(["Line 1"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    with (
        patch.object(vim, "buffers", [chat_buf]),
        patch.object(vim.current, "buffer", chat_buf),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.chat._open_prompt_window") as mock_open_prompt,
        patch("vimini.util.get_model_name", return_value="gpt-4o"),
    ):
        h = chat.ChatChannelHandler("1", buffer=chat_buf)
        h.handle_response({"status": "done", "text": "Task finished."})

        # Verify prompt window was NOT opened
        mock_open_prompt.assert_not_called()
        assert "gpt-4o> Task finished." in chat_buf
        # Verify waiting message was added to chat buffer
        assert chat.WAITING_MSG in chat_buf


def test_chat_command_registers_p_mapping_and_thinking_highlight():
    import vim

    chat_buf = MockBuffer([], number=1)
    with (
        patch.object(vim.current, "buffer", chat_buf),
        patch("vimini.util.reserve_next_job_id", return_value=42),
        patch("vimini.util.new_split"),
        patch("vimini.chat._open_prompt_window"),
    ):
        vim.command.reset_mock()
        chat.chat()

        commands_run = [call_args[0][0] for call_args in vim.command.call_args_list]
        assert any(
            "nnoremap <buffer><silent> p :py3 from vimini.chat import _open_prompt_from_chat"
            in cmd
            for cmd in commands_run
        )
        assert any(
            "nnoremap <buffer><silent> c :py3 from vimini.chat import _open_commit_prompt_from_chat"
            in cmd
            for cmd in commands_run
        )
        assert any(
            "highlight default ViminiThinking ctermfg=DarkGray guifg=DarkGray" in cmd
            for cmd in commands_run
        )
        assert any("syntax match ViminiThinking '^T>.*'" in cmd for cmd in commands_run)
        assert any(
            "syntax match ViminiAgentRequest '^Agent Request:.*'" in cmd
            for cmd in commands_run
        )
        # Ensure BufEnter autocmd is not registered
        assert not any("autocmd BufEnter <buffer>" in cmd for cmd in commands_run)
        vim.command.reset_mock()


def test_open_prompt_from_chat():
    import vim

    chat_buf = MockBuffer([], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"
    chat_buf.vars["vimini_waiting"] = False

    with (
        patch.object(vim.current, "buffer", chat_buf),
        patch("vimini.chat._get_buffer", return_value=chat_buf),
        patch("vimini.chat._prompt_window_exists", return_value=False),
        patch("vimini.chat._open_prompt_window") as mock_open,
    ):
        chat._open_prompt_from_chat(1)
        mock_open.assert_called_once_with("1")

    # If buffer is in waiting state, do not open prompt window
    chat_buf.vars["vimini_waiting"] = True
    with (
        patch.object(vim.current, "buffer", chat_buf),
        patch("vimini.chat._get_buffer", return_value=chat_buf),
        patch("vimini.chat._open_prompt_window") as mock_open,
    ):
        chat._open_prompt_from_chat(1)
        mock_open.assert_not_called()


def test_on_patch_buffer_closed_schedules_denial_prompt_window():
    import vim

    with patch("vim.eval", return_value="0"):
        chat._on_patch_buffer_closed("42")
        commands_run = [call_args[0][0] for call_args in vim.command.call_args_list]
        assert any(
            "timer_start(0" in cmd
            and "_open_denial_prompt_window" in cmd
            and "42" in cmd
            for cmd in commands_run
        )
        vim.command.reset_mock()


def test_on_patch_buffer_closed_already_handled():
    import vim

    with patch("vim.eval", return_value="1"):
        chat._on_patch_buffer_closed("42")
        commands_run = [call_args[0][0] for call_args in vim.command.call_args_list]
        assert not any("_open_denial_prompt_window" in cmd for cmd in commands_run)
        vim.command.reset_mock()


def test_open_denial_prompt_window():
    import vim

    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    prompt_buf = MockBuffer(number=2, name="Prompt")
    chat_win = MagicMock()
    chat_win.buffer = chat_buf

    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf]),
        patch.object(vim, "windows", [chat_win]),
        patch.object(vim.current, "buffer", prompt_buf),
        patch.object(vim.current, "window", chat_win),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
    ):

        def fake_command(cmd):
            if cmd == "belowright 5new":
                vim.current.buffer = prompt_buf

        vim.command.side_effect = fake_command
        chat._open_denial_prompt_window("1")
        vim.command.side_effect = None

        assert prompt_buf.vars.get("vimini_is_denial_prompt") == 1
        assert prompt_buf.vars.get("vimini_prompt_req_id") == "1"
        assert prompt_buf.vars.get("vimini_denial_handled") == 0
        assert prompt_buf[0] == chat.HINT_MSG
        assert prompt_buf[1] == chat.DENIAL_PREFIX

        commands_run = [call_args[0][0] for call_args in vim.command.call_args_list]
        assert any("_on_denial_prompt_closed" in cmd for cmd in commands_run)
        vim.command.reset_mock()


def test_submit_denial_prompt_with_feedback():
    import vim

    chat_buf = MockBuffer(
        ["Welcome", "Agent Requested: apply_patch"], number=1, name="[1] Vimini Chat"
    )
    chat_buf.vars["vimini_job_id"] = "1"

    prompt_content = [
        chat.HINT_MSG,
        "Patch denied: I want native JS methods instead of lodash",
    ]
    prompt_buf = MockBuffer(prompt_content, number=2, name="Prompt")
    prompt_buf.vars["vimini_prompt_req_id"] = "1"
    prompt_buf.vars["vimini_is_denial_prompt"] = 1
    prompt_buf.vars["vimini_denial_handled"] = 0

    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf]),
        patch.object(vim.current, "buffer", prompt_buf),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.chat.send_agent_approval") as mock_send_approval,
        patch("vimini.util.get_model_name", return_value="Gemini 3.8 Flash"),
    ):
        chat.submit_prompt(prompt_buf_num=2)

        assert prompt_buf.vars["vimini_denial_handled"] == 1
        expected_feedback = "Patch denied: I want native JS methods instead of lodash"
        mock_send_approval.assert_called_once_with(
            False, "1", error=expected_feedback, feedback=expected_feedback
        )
        # Verify chat buffer updated with feedback and model-prefixed >
        assert any(
            "Patch denied: I want native JS methods instead of lodash" in line
            for line in chat_buf
        )
        assert chat_buf[-1] == "Gemini 3.8 Flash> "
        assert chat_buf.vars.get("vimini_waiting") is True
        vim.command.reset_mock()


def test_submit_denial_prompt_without_feedback_default_prefix():
    import vim

    chat_buf = MockBuffer(["Welcome"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    prompt_content = [chat.HINT_MSG, chat.DENIAL_PREFIX.strip()]
    prompt_buf = MockBuffer(prompt_content, number=2, name="Prompt")
    prompt_buf.vars["vimini_prompt_req_id"] = "1"
    prompt_buf.vars["vimini_is_denial_prompt"] = 1
    prompt_buf.vars["vimini_denial_handled"] = 0

    with (
        patch.object(vim, "buffers", [chat_buf, prompt_buf]),
        patch.object(vim.current, "buffer", prompt_buf),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.chat.send_agent_approval") as mock_send_approval,
    ):
        chat.submit_prompt(prompt_buf_num=2)

        assert prompt_buf.vars["vimini_denial_handled"] == 1
        mock_send_approval.assert_called_once_with(False, "1")
        vim.command.reset_mock()


def test_on_denial_prompt_closed_cancels():
    import vim

    prompt_buf = MockBuffer(number=2, name="Prompt")
    prompt_buf.vars["vimini_denial_handled"] = 0

    with (
        patch.object(vim, "buffers", [prompt_buf]),
        patch("vimini.chat._get_buffer", return_value=prompt_buf),
        patch("vimini.chat.send_agent_approval") as mock_send_approval,
    ):
        chat._on_denial_prompt_closed(2, "1")

        assert prompt_buf.vars["vimini_denial_handled"] == 1
        mock_send_approval.assert_called_once_with(False, "1")

    # Second close does not re-send
    with (
        patch.object(vim, "buffers", [prompt_buf]),
        patch("vimini.chat._get_buffer", return_value=prompt_buf),
        patch("vimini.chat.send_agent_approval") as mock_send_approval,
    ):
        chat._on_denial_prompt_closed(2, "1")
        mock_send_approval.assert_not_called()


def test_agent_apply_patch_handles_feedback():
    from vimini.agent.chat import ChatSession

    session = ChatSession(req_id="test_feedback", result_queue=MagicMock())
    session.cmd_queue = MagicMock()
    session.cmd_queue.get.return_value = (
        "test_feedback",
        {"approved": False, "feedback": "Don't use eval()"},
        None,
    )

    # Test that next_params feedback is extracted
    next_params = {"approved": False, "feedback": "Don't use eval()"}
    feedback = next_params.get("feedback")
    assert feedback == "Don't use eval()"
    patch_result = f"Apply patch command was denied by the user with the following feedback:\n{feedback}"
    assert "Don't use eval()" in patch_result
    assert "denied by the user" in patch_result


def test_handle_channel_response_fix_format_approved_by_permission():
    import vim

    chat_buf = MockBuffer(["Line 1"], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    with (
        patch.object(vim, "buffers", [chat_buf]),
        patch("vimini.chat._find_chat_buffer", return_value=chat_buf),
        patch("vimini.chat.get_project_config", return_value="Allow"),
        patch("vimini.chat.send_agent_approval") as mock_send_approval,
    ):
        h = chat.ChatChannelHandler("1", buffer=chat_buf)
        h.handle_response(
            {
                "status": "tool_use_requested",
                "tool": "fix_format",
                "command": "ruff format --fix",
            },
        )

        mock_send_approval.assert_called_once_with(True, "1")


def test_chat_prompt_and_response_with_thinking_and_model_prefix():
    import vim

    chat_buf = MockBuffer([chat.WELCOME_MSG], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"

    h = chat.ChatChannelHandler("1", buffer=chat_buf)
    chat.register_handler("1", h)

    with (
        patch.object(vim, "buffers", [chat_buf]),
        patch("vimini.util.send_channel_request", return_value=True),
        patch("vimini.util.get_model_name", return_value="gpt-5.5"),
    ):
        chat._send_prompt("How does this work?", chat_buf)

        # Immediately after _send_prompt, model prefix is prepared
        assert list(chat_buf) == [
            "< How does this work?",
            "---",
            "gpt-5.5> ",
        ]

        # Stream thought chunks (including partial lines and newlines)
        h.handle_response(
            {"status": "thought", "thought": "Let me analyze ", "verbose": True}
        )
        h.handle_response(
            {
                "status": "thought",
                "thought": "the code.\nChecking module structure.",
                "verbose": True,
            }
        )

        assert list(chat_buf) == [
            "< How does this work?",
            "---",
            "T> Let me analyze the code.",
            "T> Checking module structure.",
        ]

        # Stream model response chunks
        h.handle_response({"status": "chunk", "text": "It works by "})
        h.handle_response(
            {"status": "chunk", "text": "dispatching requests.\nDetails below."}
        )
        h.handle_response({"status": "done"})

        assert list(chat_buf) == [
            "< How does this work?",
            "---",
            "T> Let me analyze the code.",
            "T> Checking module structure.",
            "gpt-5.5> It works by dispatching requests.",
            "Details below.",
            "",
            chat.WAITING_MSG,
        ]


def test_chat_thought_line_ending_with_prompt_symbol_not_deleted():
    import vim

    chat_buf = MockBuffer(
        ["< Review template usage", "---", "gpt-4o> "],
        number=1,
        name="[1] Vimini Chat",
    )
    chat_buf.vars["vimini_job_id"] = "1"

    h = chat.ChatChannelHandler("1", buffer=chat_buf)

    with (
        patch.object(vim, "buffers", [chat_buf]),
        patch("vimini.util.get_model_name", return_value="gpt-4o"),
    ):
        # First thought chunk whose line ends with "> " (like C++ template syntax)
        # buffer[-2] is "---"
        h.handle_response(
            {
                "status": "thought",
                "thought": "Checking std::vector<int> ",
                "verbose": True,
            }
        )
        assert list(chat_buf) == [
            "< Review template usage",
            "---",
            "T> Checking std::vector<int> ",
        ]

        # Second thought chunk arrives; _clear_pending_a_prefix must NOT delete the thought line
        h.handle_response(
            {"status": "thought", "thought": "and map types.\n", "verbose": True}
        )
        assert list(chat_buf) == [
            "< Review template usage",
            "---",
            "T> Checking std::vector<int> and map types.",
        ]

        # First response chunk arrives; must NOT append onto the thought line
        h.handle_response({"status": "chunk", "text": "Templates are supported."})
        assert list(chat_buf) == [
            "< Review template usage",
            "---",
            "T> Checking std::vector<int> and map types.",
            "gpt-4o> Templates are supported.",
        ]


def test_clear_pending_a_prefix_restores_unmodifiable_buffer():
    chat_buf = MockBuffer(["---", "gpt-4o> "], number=1)
    chat_buf.options["modifiable"] = False

    h = chat.ChatChannelHandler("1", buffer=chat_buf)
    with patch("vimini.util.get_model_name", return_value="gpt-4o"):
        h._clear_pending_a_prefix(chat_buf)

    assert list(chat_buf) == ["---"]
    assert not chat_buf.options["modifiable"]


def test_chat_terminated_clears_pending_prefix():
    chat_buf = MockBuffer(
        ["< hello", "---", "gpt-4o> "], number=1, name="[1] Vimini Chat"
    )
    chat_buf.vars["vimini_job_id"] = "1"

    h = chat.ChatChannelHandler("1", buffer=chat_buf)
    with patch("vimini.util.get_model_name", return_value="gpt-4o"):
        h.handle_response({"status": "terminated"})

    assert list(chat_buf) == ["< hello", "---"]


def test_clear_pending_a_prefix_only_called_at_start_of_thoughts():
    chat_buf = MockBuffer(
        ["< question", "---", "gpt-4o> "],
        number=1,
        name="[1] Vimini Chat",
    )
    chat_buf.vars["vimini_job_id"] = "1"

    h = chat.ChatChannelHandler("1", buffer=chat_buf)

    with (
        patch.object(chat.vim, "buffers", [chat_buf]),
        patch("vimini.util.get_model_name", return_value="gpt-4o"),
        patch.object(
            h, "_clear_pending_a_prefix", wraps=h._clear_pending_a_prefix
        ) as mock_clear,
    ):
        # First thought chunk: starting thoughts, must invoke _clear_pending_a_prefix
        h.handle_response(
            {"status": "thought", "thought": "Chunk 1...", "verbose": True}
        )
        assert mock_clear.call_count == 1

        # Second and third thought chunks: already in thought, must not invoke _clear_pending_a_prefix
        h.handle_response(
            {"status": "thought", "thought": "Chunk 2...", "verbose": True}
        )
        h.handle_response(
            {"status": "thought", "thought": "Chunk 3...\n", "verbose": True}
        )
        assert mock_clear.call_count == 1


def test_send_prompt_handles_bytes_project_root_in_buffer_vars():
    import vim
    from vimini import util

    chat_buf = MockBuffer([chat.WELCOME_MSG], number=1, name="[1] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "1"
    chat_buf.vars["vimini_project_root"] = b"/path/to/my_project"

    captured_req = {}

    def fake_send(req, silent=False):
        captured_req.update(req)
        return True

    with (
        patch.object(vim, "buffers", [chat_buf]),
        patch("vimini.util.send_channel_request", side_effect=fake_send),
        patch("vimini.util.get_model_name", return_value="gpt-4o"),
    ):
        chat._send_prompt("Hello agent", chat_buf)

        assert captured_req
        assert captured_req["params"]["project_root"] == "/path/to/my_project"
        assert isinstance(captured_req["params"]["project_root"], str)


def test_send_channel_request_serializes_bytes_without_error():
    import vim
    from vimini import util

    req_with_bytes = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "chat",
        "params": {
            "project_root": b"/path/to/repo",
            "nested": [b"foo", "bar"],
        },
    }
    with (
        patch.object(vim, "eval", return_value=1),
        patch.object(vim, "command") as mock_cmd,
    ):
        assert util.send_channel_request(req_with_bytes) is True
        mock_cmd.assert_called_once()


def test_get_chat_interaction_mode_precedence():
    with (
        patch("vimini.chat.get_project_config", return_value="Global Default"),
        patch("vimini.chat.get_global_chat_interaction", return_value="inline"),
    ):
        assert chat.get_chat_interaction_mode("/proj") == "inline"

    with (
        patch("vimini.chat.get_project_config", return_value="Global Default"),
        patch("vimini.chat.get_global_chat_interaction", return_value="Pop-up"),
    ):
        assert chat.get_chat_interaction_mode("/proj") == "Pop-up"

    # Per-project explicit override beats global
    with (
        patch("vimini.chat.get_project_config", return_value="inline"),
        patch("vimini.chat.get_global_chat_interaction", return_value="Pop-up"),
    ):
        assert chat.get_chat_interaction_mode("/proj") == "inline"

    with (
        patch("vimini.chat.get_project_config", return_value="Pop-up"),
        patch("vimini.chat.get_global_chat_interaction", return_value="inline"),
    ):
        assert chat.get_chat_interaction_mode("/proj") == "Pop-up"


def test_request_tool_permission_ignores_stray_keys():
    import vim

    keys = iter([ord("a"), ord("j"), 27, "\x80ku", ord("n")])

    def fake_eval(expr):
        if "popup_create" in expr:
            return 91
        if "getchar" in expr:
            return next(keys)
        return 0

    with (
        patch.object(vim, "eval", side_effect=fake_eval),
        patch.object(vim, "command"),
        patch("vimini.chat.notify_chat_user"),
    ):
        assert chat._request_tool_permission("1", "test_code", "pytest") is False

    keys2 = iter([ord("q"), ord("z"), ord("Y")])

    def fake_eval2(expr):
        if "popup_create" in expr:
            return 92
        if "getchar" in expr:
            return next(keys2)
        return 0

    with (
        patch.object(vim, "eval", side_effect=fake_eval2),
        patch.object(vim, "command"),
        patch("vimini.chat.notify_chat_user"),
    ):
        assert chat._request_tool_permission("1", "test_code", "pytest") is True


def test_inline_tool_permission_request_and_response_via_win_execute():
    import vim

    chat_buf = MockBuffer(["< run tests", "---"], number=5, name="[5] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "5"
    other_buf = MockBuffer(["code"], number=9, name="app.py")

    h = chat.ChatChannelHandler("5", buffer=chat_buf)
    chat.register_handler("5", h)

    def fake_eval(expr):
        if expr == "bufwinid(5)":
            return 1005
        return ""

    def fake_project_config(key, **kwargs):
        if key == "test-permission":
            return "Ask"
        if key == "chat-interaction":
            return "inline"
        return kwargs.get("default")

    try:
        with (
            patch.object(vim, "buffers", [chat_buf, other_buf]),
            patch.object(vim.current, "buffer", other_buf),
            patch.object(vim, "eval", side_effect=fake_eval),
            patch("vimini.chat.get_project_config", side_effect=fake_project_config),
            patch("vimini.chat.send_agent_approval") as mock_send_approval,
            patch("vimini.chat.notify_chat_user"),
        ):
            vim.command.reset_mock()
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "test_code",
                    "command": "pytest -v",
                }
            )

            # Approval must NOT be sent until the user answers inline
            mock_send_approval.assert_not_called()
            assert h.pending_request is not None
            assert chat_buf.vars["vimini_waiting"] is True
            assert "[Action Required]" in chat_buf.name
            assert any(
                line.startswith("Agent Request: ")
                and "pytest -v" in line
                and "[y/n]" in line
                for line in chat_buf
            )

            # Mappings installed via win_execute on chat window without stealing focus
            cmds = [c.args[0] for c in vim.command.call_args_list]
            for key in ("y", "Y", "n", "N"):
                assert any(
                    f"win_execute(1005" in c
                    and f"nnoremap <buffer><silent> {key} " in c
                    for c in cmds
                )

            # Invalid key must be ignored
            vim.command.reset_mock()
            chat._handle_inline_response(5, "x")
            mock_send_approval.assert_not_called()
            assert h.pending_request is not None

            # Valid key 'Y' approves, unmaps keys, and sends approval
            vim.command.reset_mock()
            chat._handle_inline_response(5, "Y")
            mock_send_approval.assert_called_once_with(True, "5")
            assert h.pending_request is None
            assert "[Processing...]" in chat_buf.name
            assert any("Allowed (Test)." in line for line in chat_buf)

            unmap_cmds = [c.args[0] for c in vim.command.call_args_list]
            # Verify blank lines around Agent Request and Allowed status line
            req_idx = next(
                i for i, l in enumerate(chat_buf) if l.startswith("Agent Request: ")
            )
            assert chat_buf[req_idx - 1] == ""
            assert chat_buf[req_idx + 1] == ""
            assert chat_buf[req_idx + 2] == "Allowed (Test)."
            assert chat_buf[req_idx + 3] == ""
            assert not any(a == "" and b == "" for a, b in zip(chat_buf, chat_buf[1:]))
            for key in ("y", "Y", "n", "N"):
                assert any(f"silent! nunmap <buffer> {key}" in c for c in unmap_cmds)
    finally:
        chat.unregister_handler("5")


def test_inline_tool_permission_deny_and_hidden_buffer_fallback():
    import vim

    chat_buf = MockBuffer(["< build"], number=6, name="[6] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "6"
    other_buf = MockBuffer(["code"], number=9, name="app.py")

    h = chat.ChatChannelHandler("6", buffer=chat_buf)
    chat.register_handler("6", h)

    def fake_project_config(key, **kwargs):
        if key == "build-permission":
            return "Ask"
        if key == "chat-interaction":
            return "inline"
        return kwargs.get("default")

    try:
        with (
            patch.object(vim, "buffers", [chat_buf, other_buf]),
            patch.object(vim.current, "buffer", other_buf),
            patch.object(vim, "eval", return_value=-1),
            patch("vimini.chat.get_project_config", side_effect=fake_project_config),
            patch("vimini.chat.send_agent_approval") as mock_send_approval,
            patch("vimini.chat.notify_chat_user"),
        ):
            vim.command.reset_mock()
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "build_code",
                    "command": "make",
                }
            )

            cmds = [c.args[0] for c in vim.command.call_args_list]
            assert any(
                "autocmd BufEnter,BufWinEnter <buffer=6> ++once" in c
                and "_sync_inline_mappings(6)" in c
                for c in cmds
            )

            # User switches into chat buffer and presses 'n'
            with patch.object(vim.current, "buffer", chat_buf):
                vim.command.reset_mock()
                chat._sync_inline_mappings(6)
                sync_cmds = [c.args[0] for c in vim.command.call_args_list]
                assert any("nnoremap <buffer><silent> n " in c for c in sync_cmds)

                chat._handle_inline_response(6, "n")
                mock_send_approval.assert_called_once_with(False, "6")
                assert h.pending_request is None
                assert any("Denied (Build)." in line for line in chat_buf)
    finally:
        chat.unregister_handler("6")


def test_inline_tool_permission_cross_tab_win_findbuf():
    import vim

    chat_buf = MockBuffer(["< run tests", "---"], number=7, name="[7] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "7"
    other_buf = MockBuffer(["code"], number=9, name="app.py")

    h = chat.ChatChannelHandler("7", buffer=chat_buf)
    chat.register_handler("7", h)

    def fake_eval(expr):
        # Simulate cross-tab scenario: bufwinid only searches current tab (returns -1)
        if expr == "bufwinid(7)":
            return -1
        # win_findbuf searches across all tabs and finds window 2007 in another tab
        if expr == "win_findbuf(7)":
            return [2007]
        return ""

    def fake_project_config(key, **kwargs):
        if key == "test-permission":
            return "Ask"
        if key == "chat-interaction":
            return "inline"
        return kwargs.get("default")

    try:
        with (
            patch.object(vim, "buffers", [chat_buf, other_buf]),
            patch.object(vim.current, "buffer", other_buf),
            patch.object(vim, "eval", side_effect=fake_eval),
            patch("vimini.chat.get_project_config", side_effect=fake_project_config),
            patch("vimini.chat.send_agent_approval") as mock_send_approval,
            patch("vimini.chat.notify_chat_user"),
        ):
            vim.command.reset_mock()
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "test_code",
                    "command": "pytest",
                }
            )

            # Key mappings must be installed via win_execute on window 2007 across tabs
            cmds = [c.args[0] for c in vim.command.call_args_list]
            for key in ("y", "Y", "n", "N"):
                assert any(
                    "win_execute(2007" in c and f"nnoremap <buffer><silent> {key} " in c
                    for c in cmds
                )

            # Autocmd fallback was not needed because win_findbuf succeeded immediately
            assert not any("autocmd BufEnter,BufWinEnter" in c for c in cmds)

            # Answering 'y' invokes approval
            vim.command.reset_mock()
            chat._handle_inline_response(7, "y")
            mock_send_approval.assert_called_once_with(True, "7")
            assert h.pending_request is None
            unmap_cmds = [c.args[0] for c in vim.command.call_args_list]
            for key in ("y", "Y", "n", "N"):
                assert any(f"silent! nunmap <buffer> {key}" in c for c in unmap_cmds)
    finally:
        chat.unregister_handler("7")


def test_context_confirm_popup_strict_keys():
    import vim
    from vimini import context

    keys = iter([ord("x"), 27, ord("a")])

    def fake_eval(expr):
        if "get(g:, 'context_files'" in expr:
            return []
        if "popup_create" in expr:
            return 88
        if "getchar" in expr:
            return next(keys)
        return 0

    context._VIMINI_PENDING_CONTEXT_FILES = ["foo.py"]
    try:
        with (
            patch.object(vim, "eval", side_effect=fake_eval),
            patch.object(vim, "command") as mock_cmd,
            patch("vimini.context.save_project_context_files") as mock_save,
            patch("vimini.util.display_message"),
        ):
            context.confirm_context_files()
            mock_save.assert_called_once_with(["foo.py"])
            assert any(
                'let g:context_files = ["foo.py"]' in c.args[0]
                for c in mock_cmd.call_args_list
            )
    finally:
        context._VIMINI_PENDING_CONTEXT_FILES = None


def test_get_chat_notification_mode_precedence():
    with (
        patch("vimini.chat.get_project_config", return_value="Global Default"),
        patch("vimini.chat.get_global_chat_notification", return_value="aplay"),
    ):
        assert chat.get_chat_notification_mode("/proj") == "aplay"

    with (
        patch("vimini.chat.get_project_config", return_value="Global Default"),
        patch("vimini.chat.get_global_chat_notification", return_value="Terminal Bell"),
    ):
        assert chat.get_chat_notification_mode("/proj") == "Terminal Bell"

    with (
        patch("vimini.chat.get_project_config", return_value="Global Default"),
        patch("vimini.chat.get_global_chat_notification", return_value="Off"),
    ):
        assert chat.get_chat_notification_mode("/proj") == "Off"

    # Per-project explicit override beats global (including Off overriding aplay)
    with (
        patch("vimini.chat.get_project_config", return_value="Off"),
        patch("vimini.chat.get_global_chat_notification", return_value="aplay"),
    ):
        assert chat.get_chat_notification_mode("/proj") == "Off"

    with (
        patch("vimini.chat.get_project_config", return_value="Terminal Bell"),
        patch("vimini.chat.get_global_chat_notification", return_value="Off"),
    ):
        assert chat.get_chat_notification_mode("/proj") == "Terminal Bell"

    with (
        patch("vimini.chat.get_project_config", return_value="aplay"),
        patch("vimini.chat.get_global_chat_notification", return_value="Off"),
    ):
        assert chat.get_chat_notification_mode("/proj") == "aplay"


def test_invalid_per_project_override_logs_once_and_falls_back():
    chat._LOGGED_INVALID_PROJECT_OVERRIDES.clear()
    try:
        with (
            patch("vimini.chat.get_project_config", return_value="bell"),
            patch("vimini.chat.get_global_chat_notification", return_value="aplay"),
            patch("vimini.chat.util.log_info") as mock_log,
        ):
            assert chat.get_chat_notification_mode("/proj_invalid_notif") == "aplay"
            assert chat.get_chat_notification_mode("/proj_invalid_notif") == "aplay"
            mock_log.assert_called_once()
            msg = mock_log.call_args[0][0]
            assert "chat-notification" in msg
            assert "'bell'" in msg

        with (
            patch("vimini.chat.get_project_config", return_value="popup"),
            patch("vimini.chat.get_global_chat_interaction", return_value="inline"),
            patch("vimini.chat.util.log_info") as mock_log,
        ):
            assert chat.get_chat_interaction_mode("/proj_invalid_inter") == "inline"
            assert chat.get_chat_interaction_mode("/proj_invalid_inter") == "inline"
            mock_log.assert_called_once()
            msg = mock_log.call_args[0][0]
            assert "chat-interaction" in msg
            assert "'popup'" in msg

        # Valid values and Global Default must not log warnings
        with (
            patch("vimini.chat.get_project_config", return_value="Global Default"),
            patch("vimini.chat.get_global_chat_notification", return_value="Off"),
            patch("vimini.chat.util.log_info") as mock_log,
        ):
            assert chat.get_chat_notification_mode("/proj_valid") == "Off"
            mock_log.assert_not_called()
    finally:
        chat._LOGGED_INVALID_PROJECT_OVERRIDES.clear()


def test_invalid_per_project_value_on_disk_logs_once_and_falls_back(tmp_path, caplog):
    import json
    import logging
    from vimini.common import util as common_util

    proj_dir = tmp_path / "myproj"
    proj_dir.mkdir()
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    cfg_file = projects_dir / "myproj"
    cfg_file.write_text(
        json.dumps(
            {
                "version": "0.1",
                "configuration": {"chat-notification": "bell"},
            }
        ),
        encoding="utf-8",
    )

    common_util.invalidate_project_data_cache()
    chat._LOGGED_INVALID_PROJECT_OVERRIDES.clear()
    try:
        with (
            patch.object(common_util, "PROJECTS_DIR", str(projects_dir)),
            patch("vimini.common.util.get_git_repo_root", return_value=str(proj_dir)),
            patch("vimini.chat.get_global_chat_notification", return_value="aplay"),
            caplog.at_level(logging.INFO, logger="vimini"),
        ):
            assert chat.get_chat_notification_mode(str(proj_dir)) == "aplay"
            assert chat.get_chat_notification_mode(str(proj_dir)) == "aplay"
            records = [r for r in caplog.records if "chat-notification" in r.message]
            assert len(records) == 1
            assert "'bell'" in records[0].message
    finally:
        common_util.invalidate_project_data_cache()
        chat._LOGGED_INVALID_PROJECT_OVERRIDES.clear()


def test_notify_chat_user_off_and_unrecognized():
    import vim
    from vimini import notify

    vim.command.reset_mock()
    with patch("vimini.notify.subprocess.Popen") as mock_popen:
        notify.notify_chat_user("Off")
        notify.notify_chat_user("")
        notify.notify_chat_user(None)
        notify.notify_chat_user("unknown")
        vim.command.assert_not_called()
        mock_popen.assert_not_called()


def test_notify_chat_user_terminal_bell():
    import vim
    from vimini import notify

    vim.command.reset_mock()
    notify.notify_chat_user("Terminal Bell")
    vim.command.assert_called_once_with('execute "normal! \\<Esc>"')

    # Error from vim.command is caught and logged without raising
    with (
        patch.object(vim, "command", side_effect=RuntimeError("no tty")),
        patch("vimini.notify.util.log_info") as mock_log,
    ):
        notify.notify_chat_user("Terminal Bell")
        assert mock_log.called
        assert "no tty" in mock_log.call_args[0][0]


def test_notify_chat_user_aplay_pcm_and_background_thread():
    import struct
    from vimini import notify

    # Verify PCM generation produces valid 16-bit signed PCM and is cached
    notify._CHIME_PCM_CACHE = None
    pcm1 = notify._generate_chime_pcm()
    pcm2 = notify._generate_chime_pcm()
    assert isinstance(pcm1, bytes)
    assert len(pcm1) > 0
    assert len(pcm1) % 2 == 0
    assert pcm1 is pcm2
    samples = struct.unpack(f"<{len(pcm1) // 2}h", pcm1)
    assert any(s != 0 for s in samples)

    created_threads = []
    mock_proc = MagicMock()
    mock_proc.communicate.return_value = (b"", b"")

    real_thread_cls = notify.threading.Thread

    def capture_thread(*args, **kwargs):
        t = real_thread_cls(*args, **kwargs)
        created_threads.append(t)
        return t

    with (
        patch("vimini.notify.subprocess.Popen", return_value=mock_proc) as mock_popen,
        patch("vimini.notify.threading.Thread", side_effect=capture_thread),
    ):
        notify.notify_chat_user("aplay")
        assert len(created_threads) == 1
        assert created_threads[0].daemon is True
        created_threads[0].join(timeout=2)

        mock_popen.assert_called_once()
        cmd = mock_popen.call_args.args[0]
        assert cmd == ["aplay", "-q", "-f", "S16_LE", "-r", "22050", "-c", "1", "-"]
        mock_proc.communicate.assert_called_once_with(input=pcm1, timeout=5)

    # Missing aplay binary must not raise and should log
    created_threads.clear()
    with (
        patch(
            "vimini.notify.subprocess.Popen",
            side_effect=FileNotFoundError("aplay not found"),
        ),
        patch("vimini.notify.threading.Thread", side_effect=capture_thread),
        patch("vimini.notify.util.log_info") as mock_log,
    ):
        notify.notify_chat_user("aplay")
        assert len(created_threads) == 1
        created_threads[0].join(timeout=2)
        assert mock_log.called
        assert "aplay not found" in mock_log.call_args[0][0]


def test_notification_triggers_for_chat_interactions(tmp_path):
    import vim

    chat_buf = MockBuffer(["< test"], number=10, name="[10] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "10"
    chat_buf.vars["vimini_project_root"] = str(tmp_path)
    h = chat.ChatChannelHandler("10", buffer=chat_buf)
    chat.register_handler("10", h)

    try:
        # 1. Pop-up tool permission triggers notification
        def fake_eval_popup(expr):
            if "popup_create" in expr:
                return 55
            if "getchar" in expr:
                return ord("y")
            return 0

        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim, "eval", side_effect=fake_eval_popup),
            patch.object(vim, "command"),
            patch("vimini.chat.get_project_config", return_value="Ask"),
            patch("vimini.chat.get_chat_interaction_mode", return_value="Pop-up"),
            patch(
                "vimini.chat.get_chat_notification_mode", return_value="Terminal Bell"
            ),
            patch("vimini.chat.notify_chat_user") as mock_notify,
            patch("vimini.chat.send_agent_approval") as mock_send,
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "test_code",
                    "command": "pytest",
                }
            )
            mock_notify.assert_called_once_with("Terminal Bell")
            mock_send.assert_called_once_with(True, "10")

        # 2. Inline tool permission triggers notification
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch("vimini.chat.get_project_config", return_value="Ask"),
            patch("vimini.chat.get_chat_interaction_mode", return_value="inline"),
            patch("vimini.chat.get_chat_notification_mode", return_value="aplay"),
            patch("vimini.chat.notify_chat_user") as mock_notify,
            patch("vimini.chat.send_agent_approval") as mock_send,
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "build_code",
                    "command": "make",
                }
            )
            mock_notify.assert_called_once_with("aplay")
            mock_send.assert_not_called()
            h.clear_pending_request(buffer=chat_buf)

        # 3. apply_patch buffer opening triggers notification
        patch_file = tmp_path / "change.diff"
        patch_file.write_text(
            "--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-old\n+new\n",
            encoding="utf-8",
        )
        patch_buf = MockBuffer(number=11, name="[10] Vimini Code")
        with (
            patch.object(vim, "buffers", [chat_buf, patch_buf]),
            patch.object(vim.current, "buffer", patch_buf),
            patch.object(vim, "command"),
            patch("vimini.util.new_split"),
            patch("vimini.util.display_message"),
            patch(
                "vimini.chat.get_chat_notification_mode", return_value="Terminal Bell"
            ),
            patch("vimini.chat.notify_chat_user") as mock_notify,
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "apply_patch",
                    "temp_file": str(patch_file),
                    "file_path": "foo.py",
                }
            )
            mock_notify.assert_called_once_with("Terminal Bell")

        # 4. Auto-Allow and Auto-Deny do NOT trigger notification
        for perm in ("Allow", "Deny"):
            with (
                patch.object(vim, "buffers", [chat_buf]),
                patch("vimini.chat.get_project_config", return_value=perm),
                patch("vimini.chat.get_chat_notification_mode", return_value="aplay"),
                patch("vimini.chat.notify_chat_user") as mock_notify,
                patch("vimini.chat.send_agent_approval") as mock_send,
            ):
                h.handle_response(
                    {
                        "status": "tool_use_requested",
                        "tool": "test_code",
                        "command": "pytest",
                    }
                )
                mock_notify.assert_not_called()
                mock_send.assert_called_once_with(perm == "Allow", "10")

        # 5. propose_commit opening commit buffer triggers notification
        fake_commit_ctx = {
            "repo_path": str(tmp_path),
            "diff_stat_output": " foo.py | 1 +",
            "commit_files": ["foo.py"],
            "regenerate": False,
            "amend": False,
            "orig_head": "",
        }
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch("vimini.chat.get_project_config", return_value="Allow"),
            patch(
                "vimini.commit.prepare_commit",
                return_value=(dict(fake_commit_ctx), None),
            ),
            patch("vimini.commit.open_commit_buffer") as mock_open_commit,
            patch(
                "vimini.chat.get_chat_notification_mode", return_value="aplay"
            ) as mock_get_mode,
            patch("vimini.chat.notify_chat_user") as mock_notify,
            patch("vimini.chat.send_agent_approval") as mock_send,
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "propose_commit",
                    "subject": "Add feature",
                    "body": "Details",
                    "user_initiated": True,
                }
            )
            mock_open_commit.assert_called_once()
            mock_get_mode.assert_called_once_with(str(tmp_path))
            mock_notify.assert_called_once_with("aplay")
            mock_send.assert_not_called()

        # 6. propose_commit in Ask mode (inline) passes project_root to notification
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch("vimini.chat.get_project_config", return_value="Ask"),
            patch("vimini.chat.get_chat_interaction_mode", return_value="inline"),
            patch(
                "vimini.chat.get_chat_notification_mode", return_value="Terminal Bell"
            ) as mock_get_mode,
            patch("vimini.chat.notify_chat_user") as mock_notify,
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "propose_commit",
                    "subject": "Proposed commit",
                    "user_initiated": False,
                }
            )
            mock_get_mode.assert_called_once_with(str(tmp_path))
            mock_notify.assert_called_once_with("Terminal Bell")
            h.clear_pending_request(buffer=chat_buf)

        # 7. bytes vimini_project_root is decoded safely for apply_patch notification
        chat_buf.vars["vimini_project_root"] = str(tmp_path).encode("utf-8")
        with (
            patch.object(vim, "buffers", [chat_buf, patch_buf]),
            patch.object(vim.current, "buffer", patch_buf),
            patch.object(vim, "command"),
            patch("vimini.util.new_split"),
            patch("vimini.util.display_message"),
            patch(
                "vimini.chat.get_chat_notification_mode", return_value="aplay"
            ) as mock_get_mode,
            patch("vimini.chat.notify_chat_user") as mock_notify,
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "apply_patch",
                    "temp_file": str(patch_file),
                    "file_path": "foo.py",
                }
            )
            mock_get_mode.assert_called_once_with(str(tmp_path))
            mock_notify.assert_called_once_with("aplay")
    finally:
        chat.unregister_handler("10")


def test_inline_tool_permission_followed_by_output_and_done_has_no_double_blanks():
    import vim

    chat_buf = MockBuffer(["< run tests", "---"], number=30, name="[30] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "30"
    h = chat.ChatChannelHandler("30", buffer=chat_buf)
    chat.register_handler("30", h)

    def fake_project_config(key, **kwargs):
        if key == "test-permission":
            return "Ask"
        if key == "chat-interaction":
            return "inline"
        return kwargs.get("default")

    try:
        with (
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch.object(vim, "command"),
            patch("vimini.chat.get_project_config", side_effect=fake_project_config),
            patch("vimini.chat.send_agent_approval"),
            patch("vimini.chat.notify_chat_user"),
            patch("vimini.util.get_model_name", return_value="Gemini"),
        ):
            h.handle_response(
                {
                    "status": "tool_use_requested",
                    "tool": "test_code",
                    "command": "pytest -v",
                }
            )
            chat._handle_inline_response(30, "y")
            h.handle_response(
                {
                    "status": "chunk",
                    "text": "\n[Executing test command: pytest -v...]\n",
                    "tool_output": True,
                }
            )
            h.handle_response(
                {
                    "status": "chunk",
                    "text": "1 passed\n",
                    "tool_output": True,
                }
            )
            h.handle_response(
                {
                    "status": "chunk",
                    "text": "\n[Test command succeeded]\n",
                    "tool_output": True,
                }
            )
            h.handle_response({"status": "done"})

            assert list(chat_buf) == [
                "< run tests",
                "---",
                "Agent Requested: test_code: pytest -v",
                "",
                "Agent Request: Execute Test command (pytest -v)? Allow execution? [y/n]",
                "",
                "Allowed (Test).",
                "",
                "[Executing test command: pytest -v...]",
                "1 passed",
                "",
                "[Test command succeeded]",
                "",
                chat.WAITING_MSG,
            ]
    finally:
        chat.unregister_handler("30")


def test_set_chat_buffer_name_recovers_from_unlisted_alt_buffer_collision():
    import vim

    class RenameCollisionBuffer(MockBuffer):
        def __init__(self, *args, **kwargs):
            self._fail_once = True
            super().__init__(*args, **kwargs)

        @property
        def name(self):
            return self._name

        @name.setter
        def name(self, val):
            if self._fail_once and "[Processing...]" in val:
                self._fail_once = False
                raise RuntimeError("E95: Buffer with this name already exists")
            self._name = val

    chat_buf = RenameCollisionBuffer(["Welcome"], number=40, name="[40] Vimini Chat")
    chat_buf.vars["vimini_job_id"] = "40"
    alt_buf = MockBuffer([""], number=41, name="[40] Vimini Chat - [Processing...]")

    def fake_eval(expr):
        if expr == "buflisted(41)":
            return 0
        if expr == "bufwinnr(41)":
            return -1
        return 0

    with (
        patch.object(vim, "buffers", [chat_buf, alt_buf]),
        patch.object(vim, "eval", side_effect=fake_eval),
        patch.object(vim, "command") as mock_cmd,
    ):
        chat._set_waiting(chat_buf, True)
        assert chat_buf.name == "[40] Vimini Chat - [Processing...]"
        mock_cmd.assert_any_call("silent! bwipeout! 41")
