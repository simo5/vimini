import sys
import os
from unittest.mock import MagicMock, patch

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)

from vimini import util
from vimini import review
from vimini import handler
from vimini import main


class MockVimDictionary:
    """Simulates vim.Dictionary which does not inherit from dict."""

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

    def append(self, item):
        if isinstance(item, list):
            self.extend(item)
        else:
            super().append(item)


def test_find_buffer_by_job_id_with_vim_dictionary():
    import vim

    buf1 = MockBuffer(["Hello"], number=1, name="[10] Vimini Review [->G?]")
    buf1.vars["vimini_job_id"] = "10"

    buf2 = MockBuffer(["World"], number=2, name="[11] Vimini Chat")
    buf2.vars["vimini_job_id"] = "11"

    with patch.object(vim, "buffers", [buf1, buf2]):
        found = util.find_buffer_by_job_id("10")
        assert found is buf1
        assert found.number == 1

        # Test bytes job_id
        found_bytes = util.find_buffer_by_job_id(b"11")
        assert found_bytes is buf2

        # Test non-existent
        assert util.find_buffer_by_job_id("99") is None


def test_find_buffer_by_job_id_fallback_name_hint():
    import vim

    # Buffer where vars["vimini_job_id"] was not set
    buf = MockBuffer([], number=5, name="[42] Vimini Review [->G?]")

    with patch.object(vim, "buffers", [buf]):
        found = util.find_buffer_by_job_id("42", name_hint="Vimini Review")
        assert found is buf


def test_write_to_buffer_appends_and_redraws():
    import vim

    buf = MockBuffer(["Initial line"], number=1)
    with patch.object(vim, "buffers", [buf]), patch.object(vim, "command") as mock_cmd:
        util.write_to_buffer(buf, "Appended line", append_to_last=False, redraw=True)
        assert "Appended line" in buf
        mock_cmd.assert_any_call("redraw")


def test_write_to_buffer_protects_agent_request_line_for_list_content():
    import vim

    buf = MockBuffer(
        ["Agent Request: Execute Test command (pytest)? Allow execution? [y/n]"],
        number=1,
    )
    with patch.object(vim, "buffers", [buf]), patch.object(vim, "command"):
        util.write_to_buffer(
            buf, ["T> Thinking next step"], append_to_last=True, redraw=False
        )
    assert list(buf) == [
        "Agent Request: Execute Test command (pytest)? Allow execution? [y/n]",
        "T> Thinking next step",
    ]


def test_find_buffer_by_job_id_prefers_job_id_var_over_name_hint():
    import vim

    stale_alt = MockBuffer([""], number=1, name="[10] Vimini Chat")
    real_buf = MockBuffer(
        ["Hello"], number=2, name="[10] Vimini Chat - [Action Required]"
    )
    real_buf.vars["vimini_job_id"] = "10"

    with patch.object(vim, "buffers", [stale_alt, real_buf]):
        found = util.find_buffer_by_job_id("10", name_hint="Vimini Chat")
        assert found is real_buf


def test_review_channel_handler_thought_and_chunk():
    import vim

    buf = MockBuffer([], number=10, name="[10] Vimini Review [->G?]")
    buf.vars["vimini_job_id"] = "10"

    h = review.ReviewChannelHandler("10", buffer=buf)
    handler.register_handler("10", h)

    with (
        patch.object(vim, "buffers", [buf]),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim, "eval", return_value="on"),
    ):
        # Test thought response via main.handle_channel_message dispatch
        main.handle_channel_message(
            {
                "id": "10",
                "result": {
                    "status": "thought",
                    "thought": "Thinking about security...",
                    "verbose": True,
                },
            }
        )
        assert any("T> Thinking about security..." in line for line in buf)
        assert "[<-G]" in buf.name

        # Test tool_use_requested response
        main.handle_channel_message(
            {
                "id": "10",
                "result": {
                    "status": "tool_use_requested",
                    "tool": "read_file",
                    "args": {"filepath": "foo.py"},
                },
            }
        )
        assert any("read_file" in line for line in buf)

        # Test chunk response
        main.handle_channel_message(
            {
                "id": "10",
                "result": {"status": "chunk", "text": "This is the review feedback."},
            }
        )
        assert any("========== REVIEW START ==========" in line for line in buf)
        assert any("This is the review feedback." in line for line in buf)

        # Test completed response
        with patch("vimini.util.display_message") as mock_display:
            main.handle_channel_message(
                {
                    "id": "10",
                    "result": {"status": "completed"},
                }
            )
            mock_display.assert_called_once_with("Review completed.")
            assert buf.name == "[10] Vimini Review"
            # Finished handler should be unregistered
            assert handler.get_handler("10") is None


def test_review_channel_handler_limit_reached():
    import vim

    buf = MockBuffer([], number=12, name="[12] Vimini Review [->G?]")
    buf.vars["vimini_job_id"] = "12"

    h = review.ReviewChannelHandler("12", buffer=buf)
    handler.register_handler("12", h)

    with patch("vimini.util.display_message") as mock_display:
        main.handle_channel_message(
            {
                "id": "12",
                "result": {
                    "status": "completed",
                    "limit_reached": True,
                    "max_turns": 30,
                },
            }
        )
        mock_display.assert_called_once_with(
            "Review stopped: reached maximum tool iteration limit (30 turns).",
            error=True,
            history=True,
        )
        assert handler.get_handler("12") is None


def test_review_channel_handler_error():
    import vim

    buf = MockBuffer([], number=11, name="[11] Vimini Review")
    h = review.ReviewChannelHandler("11", buffer=buf)
    handler.register_handler("11", h)

    with patch("vimini.util.display_message") as mock_display:
        main.handle_channel_message(
            {
                "id": "11",
                "error": {"message": "Model timeout"},
            }
        )
        assert any("Error: Model timeout" in line for line in buf)
        mock_display.assert_called_once_with("Error: Model timeout", error=True)
        assert handler.get_handler("11") is None


def test_review_assigns_job_id_to_non_dict_vars():
    import vim

    review_buf = MockBuffer(["def foo(): pass"], number=20, name="sample.py")
    # review_buf.vars is MockVimDictionary, which is NOT an instance of dict
    assert not isinstance(review_buf.vars, dict)

    with (
        patch.object(vim.current, "buffer", review_buf),
        patch.object(vim, "eval", return_value="python"),
        patch("vimini.util.reserve_next_job_id", return_value=99),
        patch("vimini.util.new_split"),
        patch("vim.command"),
        patch("vimini.util.send_channel_request"),
        patch("vim.eval", return_value="markdown"),
    ):
        review.review("Test prompt")

        # Verify vimini_job_id was successfully assigned to vars
        assert review_buf.vars.get("vimini_job_id") == "99"


def test_get_model_name_non_gemini_backend_does_not_call_get_client():
    util._MODEL_NAME = None
    util._BACKEND = "Local"
    util._MODEL = "llama3"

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

    with (
        patch("vimini.common.config.get_global_config", return_value=config),
        patch("vimini.util.get_client") as mock_get_client,
    ):
        name = util.get_model_name()
        assert name == "llama3"
        assert not mock_get_client.called


def test_get_model_name_custom_genai_backend_calls_client():
    util._MODEL_NAME = None
    util._BACKEND = "Work Gemini"
    util._MODEL = "gemini-work"

    config = {
        "active_backend": "Work Gemini",
        "backends": {
            "Work Gemini": {
                "api": "genai",
                "api_key_file": "~/.config/work-gemini.token",
                "default_model": "gemini-work",
            }
        },
    }
    mock_client = MagicMock()
    mock_info = MagicMock()
    mock_info.display_name = "Work Gemini Display"
    mock_client.models.get.return_value = mock_info

    with (
        patch("vimini.common.config.get_global_config", return_value=config),
        patch("vimini.util.get_client", return_value=mock_client),
    ):
        assert util.get_model_name() == "Work Gemini Display"
        mock_client.models.get.assert_called_once_with(model="gemini-work")


def test_get_model_name_cached():
    util._MODEL_NAME = "Cached Display Name"
    util._BACKEND = "Gemini"
    util._MODEL = "gemini-3.8-flash"

    with patch("vimini.util.get_client") as mock_get_client:
        name = util.get_model_name()
        assert name == "Cached Display Name"
        assert not mock_get_client.called


def test_get_model_name_gemini_calls_client():
    util._MODEL_NAME = None
    util._BACKEND = "Gemini"
    util._MODEL = "gemini-3.8-flash"

    mock_client = MagicMock()
    mock_info = MagicMock()
    mock_info.display_name = "Gemini 3.8 Flash"
    mock_client.models.get.return_value = mock_info

    with patch("vimini.util.get_client", return_value=mock_client):
        name = util.get_model_name()
        assert name == "Gemini 3.8 Flash"
        assert util._MODEL_NAME == "Gemini 3.8 Flash"
        mock_client.models.get.assert_called_once_with(model="gemini-3.8-flash")


def test_setup_highlights_default_and_custom():
    import vim

    with patch.object(vim, "command") as mock_cmd:
        # Test with default config
        util.setup_highlights({})
        commands = [call.args[0] for call in mock_cmd.call_args_list]
        assert (
            "highlight default ViminiThinking ctermfg=DarkGray guifg=DarkGray"
            in commands
        )
        assert (
            "highlight default ViminiPrompt ctermfg=DarkBlue guifg=DarkBlue" in commands
        )
        assert "highlight default ViminiWaiting ctermfg=Green guifg=Green" in commands
        assert any("ViminiService" in c and "cterm=italic" in c for c in commands)
        assert "highlight default ViminiAgentRequest ctermfg=Red guifg=Red" in commands

    with patch.object(vim, "command") as mock_cmd:
        # Test with custom UI preferences
        custom_cfg = {
            "ui": {
                "thinking_color": "Cyan",
                "prompt_color": "Yellow",
                "service_color": "ctermfg=244 guifg=#808080",
                "agent_request_color": "Magenta",
            }
        }
        util.setup_highlights(custom_cfg)
        commands = [call.args[0] for call in mock_cmd.call_args_list]
        assert "highlight ViminiThinking ctermfg=Cyan guifg=Cyan" in commands
        assert "highlight ViminiPrompt ctermfg=Yellow guifg=Yellow" in commands
        assert (
            "highlight ViminiService ctermfg=244 guifg=#808080 cterm=italic gui=italic"
            in commands
        )
        assert "highlight default ViminiWaiting ctermfg=Green guifg=Green" in commands
        assert "highlight ViminiAgentRequest ctermfg=Magenta guifg=Magenta" in commands


def test_prompt_popup_choice_ignores_invalid_keys_until_valid():
    import vim

    keys = iter(
        [
            ord("x"),
            ord("j"),
            27,  # Esc
            "\x80ku",  # Up arrow special key
            "",
            0,
            str(ord("Y")),  # Vim returns numeric string
        ]
    )
    closed_ids = []

    def fake_eval(expr):
        if "popup_create" in expr:
            return 55
        if "getchar" in expr:
            return next(keys)
        if "popup_close" in expr:
            closed_ids.append(expr)
            return 0
        return ""

    with patch.object(vim, "eval", side_effect=fake_eval), patch.object(vim, "command"):
        res = util.prompt_popup_choice(
            ["Allow? [y/n]"], title=" Confirm ", valid_keys=("y", "n")
        )
        assert res == "y"
        assert closed_ids == ["popup_close(55)"]


def test_prompt_popup_choice_supports_custom_valid_keys():
    import vim

    keys = iter([ord("q"), ord("z"), ord("A")])

    def fake_eval(expr):
        if "popup_create" in expr:
            return 77
        if "getchar" in expr:
            return next(keys)
        return 0

    with patch.object(vim, "eval", side_effect=fake_eval), patch.object(vim, "command"):
        res = util.prompt_popup_choice(
            ["Accept? [y/n/a]"], title=" Context ", valid_keys=("y", "n", "a")
        )
        assert res == "a"
