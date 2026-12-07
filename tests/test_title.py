import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(
    0, os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "python3"))
)


class MockBuffer(list):
    def __init__(self, number=1, name="", options=None, vars_dict=None):
        super().__init__([""])
        self.number = number
        self.name = name
        self.options = dict(options or {})
        self.vars = dict(vars_dict or {})


@pytest.fixture(autouse=True)
def reset_title_state():
    from vimini import title

    title._ACTIVE = False
    title._PROJECT_ROOT = None
    title._PROJECT_NAME = None
    title._DIALOG_NOTIFICATIONS.clear()
    title._BUFFER_NOTIFICATIONS.clear()
    title._ORIG_TITLE_SAVED = False
    title._ORIG_TITLE = None
    title._ORIG_TITLESTRING = None
    yield
    title._ACTIVE = False
    title._PROJECT_ROOT = None
    title._PROJECT_NAME = None
    title._DIALOG_NOTIFICATIONS.clear()
    title._BUFFER_NOTIFICATIONS.clear()
    title._ORIG_TITLE_SAVED = False
    title._ORIG_TITLE = None
    title._ORIG_TITLESTRING = None


def _make_eval_stub(
    has_title=1,
    has_key_input_pre=1,
    has_mode_changed=1,
    has_option_set=1,
    orig_saved=0,
    orig_title=0,
    orig_titlestring="",
):
    def fake_eval(expr):
        if expr == "has('title')":
            return has_title
        if expr == "exists('##KeyInputPre')":
            return has_key_input_pre
        if expr == "exists('##ModeChanged')":
            return has_mode_changed
        if expr == "exists('##OptionSet')":
            return has_option_set
        if "_vimini_orig_title_saved" in expr:
            return orig_saved
        if "_vimini_orig_titlestring" in expr:
            return orig_titlestring
        if "_vimini_orig_title" in expr:
            return orig_title
        return ""

    return fake_eval


def test_initialize_disabled_by_default_does_not_touch_vim_options():
    import vim
    from vimini import title

    vim_opts = {"title": False, "titlestring": "user-title"}
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command") as mock_cmd,
        patch("vimini.title.get_git_repo_root") as mock_root,
    ):
        res = title.initialize_terminal_title({"manage_terminal_title": False})
        assert res is False
        assert title.is_active() is False
        assert vim_opts == {"title": False, "titlestring": "user-title"}
        mock_root.assert_not_called()
        mock_cmd.assert_not_called()


def test_initialize_outside_project_root_does_not_override_title():
    import vim
    from vimini import title

    vim_opts = {"title": False, "titlestring": "my-custom-title"}
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub(has_title=1)),
        patch.object(vim, "command") as mock_cmd,
        patch("vimini.title.get_git_repo_root", return_value=None),
    ):
        res = title.initialize_terminal_title(
            {"manage_terminal_title": True}, start_dir="/etc"
        )
        assert res is False
        assert title.is_active() is False
        assert vim_opts == {"title": False, "titlestring": "my-custom-title"}
        mock_cmd.assert_not_called()


def test_initialize_without_vim_title_support_is_noop():
    import vim
    from vimini import title

    vim_opts = {"title": False, "titlestring": "orig"}
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub(has_title=0)),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
    ):
        res = title.initialize_terminal_title({"manage_terminal_title": True})
        assert res is False
        assert title.is_active() is False
        assert vim_opts == {"title": False, "titlestring": "orig"}


def test_reload_recovery_clears_autocmds_and_restores_title_when_disabled():
    import vim
    from vimini import title

    # Simulate state right after :ViminiReload: module globals are reset
    # (_ACTIVE=False, _ORIG_TITLE_SAVED=False) while Vim still holds saved g: vars.
    vim_opts = {"title": True, "titlestring": "my-proj: app.py"}
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(
            vim,
            "eval",
            side_effect=_make_eval_stub(
                orig_saved=1, orig_title=0, orig_titlestring="user-orig-\U0001f680"
            ),
        ),
        patch.object(vim, "command") as mock_cmd,
    ):
        res = title.initialize_terminal_title({"manage_terminal_title": False})
        assert res is False
        assert title.is_active() is False
        assert vim_opts["title"] is False
        assert vim_opts["titlestring"] == "user-orig-\U0001f680"
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        assert "augroup vimini_terminal_title" in cmds
        assert "autocmd!" in cmds
        assert "unlet! g:_vimini_orig_title_saved" in cmds

    # Same recovery when enabled after reload, but now outside any git repo
    vim_opts = {"title": True, "titlestring": "my-proj: app.py"}
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(
            vim,
            "eval",
            side_effect=_make_eval_stub(
                orig_saved=1, orig_title=1, orig_titlestring="outside-orig"
            ),
        ),
        patch.object(vim, "command") as mock_cmd,
        patch("vimini.title.get_git_repo_root", return_value=None),
    ):
        res = title.initialize_terminal_title({"manage_terminal_title": True})
        assert res is False
        assert vim_opts["title"] is True
        assert vim_opts["titlestring"] == "outside-orig"
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        assert "augroup vimini_terminal_title" in cmds
        assert "unlet! g:_vimini_orig_title_saved" in cmds


def test_save_original_titlestring_preserves_non_bmp_unicode():
    import vim
    from vimini import title

    vim_opts = {"title": True, "titlestring": "dev \U0001f680 vim"}
    file_buf = MockBuffer(number=1, name="/work/my-proj/app.py")
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim.current, "buffer", file_buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/my-proj"),
    ):
        assert title.initialize_terminal_title({"manage_terminal_title": True}) is True
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        save_cmd = next(
            c for c in cmds if c.startswith("let g:_vimini_orig_titlestring = ")
        )
        assert "\U0001f680" in save_cmd
        assert "\\ud83d" not in save_cmd.lower()


def test_initialize_in_project_sets_title_and_formats_buffers():
    import vim
    from vimini import title

    vim_opts = {"title": False, "titlestring": "orig-title"}
    file_buf = MockBuffer(number=1, name="/work/my-proj/src/app.py")

    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim.current, "buffer", file_buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/my-proj/"),
    ):
        res = title.initialize_terminal_title({"manage_terminal_title": True})
        assert res is True
        assert title.is_active() is True
        assert vim_opts["title"] is True
        assert vim_opts["titlestring"] == "my-proj: app.py"
        # Autocmd group installed including OptionSet buftype
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        assert any("augroup vimini_terminal_title" in c for c in cmds)
        assert any("VimEnter,BufEnter,WinEnter,BufFilePost" in c for c in cmds)
        assert any("OptionSet buftype" in c for c in cmds)

        # Vimini Chat buffer shows short "Chat" label without altering buffer name
        chat_buf = MockBuffer(
            number=2,
            name="[1] Vimini Chat - [Processing...]",
            options={"buftype": "nofile"},
        )
        title.update_title(chat_buf)
        assert vim_opts["titlestring"] == "my-proj: Chat"
        assert chat_buf.name == "[1] Vimini Chat - [Processing...]"

        # Chat prompt buffer shows "Chat"
        prompt_buf = MockBuffer(
            number=3,
            name="Prompt",
            options={"buftype": "nofile"},
            vars_dict={"vimini_prompt_req_id": "1"},
        )
        title.update_title(prompt_buf)
        assert vim_opts["titlestring"] == "my-proj: Chat"

        # Chat patch buffer shows "Patch"
        patch_buf = MockBuffer(
            number=4,
            name="[1] Vimini Code",
            options={"buftype": "nofile"},
            vars_dict={"vimini_is_chat_patch": 1},
        )
        title.update_title(patch_buf)
        assert vim_opts["titlestring"] == "my-proj: Patch"

        # Standalone :ViminiCode buffer shows "Code"
        code_buf = MockBuffer(
            number=5, name="[2] Vimini Code [->G]", options={"buftype": "nofile"}
        )
        title.update_title(code_buf)
        assert vim_opts["titlestring"] == "my-proj: Code"

        # Review, Thoughts, Commit, Config, Global Config, etc.
        nofile = {"buftype": "nofile"}
        assert (
            title.format_title(
                MockBuffer(name="[3] Vimini Review [->G?]", options=nofile)
            )
            == "my-proj: Review"
        )
        assert (
            title.format_title(MockBuffer(name="[3] Vimini Thoughts", options=nofile))
            == "my-proj: Thoughts"
        )
        assert (
            title.format_title(
                MockBuffer(
                    name="/tmp/tmp1234.gitcommit",
                    vars_dict={"vimini_commit_tmp_file": "/tmp/tmp1234.gitcommit"},
                )
            )
            == "my-proj: Commit"
        )
        assert (
            title.format_title(MockBuffer(name="ViminiProjectConfig", options=nofile))
            == "my-proj: Config"
        )
        assert (
            title.format_title(MockBuffer(name="ViminiGlobalConfig", options=nofile))
            == "my-proj: Global Config"
        )
        assert (
            title.format_title(MockBuffer(name="ViminiContextFiles", options=nofile))
            == "my-proj: Context Files"
        )
        assert (
            title.format_title(MockBuffer(name="Vimini Files", options=nofile))
            == "my-proj: Files"
        )
        assert (
            title.format_title(
                MockBuffer(name="Vimini File Info: foo.py", options=nofile)
            )
            == "my-proj: File Info"
        )
        assert (
            title.format_title(
                MockBuffer(name="Vimini File Info: src/nested/foo.py", options=nofile)
            )
            == "my-proj: File Info"
        )
        assert (
            title.format_title(
                MockBuffer(
                    name="/work/my-proj/Vimini File Info: src/nested/foo.py",
                    options=nofile,
                )
            )
            == "my-proj: File Info"
        )
        assert (
            title.format_title(MockBuffer(name="ViminiModels", options=nofile))
            == "my-proj: Models"
        )
        assert (
            title.format_title(MockBuffer(name="ViminiRipGrep", options=nofile))
            == "my-proj: RipGrep"
        )
        assert (
            title.format_title(MockBuffer(name="Vimini Status", options=nofile))
            == "my-proj: Status"
        )
        assert (
            title.format_title(MockBuffer(name="Vimini Help", options=nofile))
            == "my-proj: Help"
        )
        assert (
            title.format_title(MockBuffer(name="Git Diff", options=nofile))
            == "my-proj: Diff"
        )
        # Regular files starting with "Vimini" are NOT mangled
        assert (
            title.format_title(MockBuffer(name="/work/my-proj/ViminiHelper.py"))
            == "my-proj: ViminiHelper.py"
        )
        assert (
            title.format_title(MockBuffer(name="/work/my-proj/ViminiConfig.json"))
            == "my-proj: ViminiConfig.json"
        )
        assert (
            title.format_title(MockBuffer(name="/work/my-proj/ViminiGlobalConfig"))
            == "my-proj: ViminiGlobalConfig"
        )
        assert (
            title.format_title(MockBuffer(name="/work/my-proj/Vimini Status"))
            == "my-proj: Vimini Status"
        )
        # Unnamed buffer shows just project name
        assert title.format_title(MockBuffer(name="")) == "my-proj"

        # Disabling restores original title settings
        title.configure_from_global_config({"manage_terminal_title": False})
        assert title.is_active() is False
        assert vim_opts["title"] is False
        assert vim_opts["titlestring"] == "orig-title"


def test_initialize_cleans_up_partial_state_on_failure():
    import vim
    from vimini import title

    class FailingOptions(dict):
        def __setitem__(self, key, value):
            if key == "title" and value is True:
                raise RuntimeError("title option failed")
            super().__setitem__(key, value)

    # First initialize cleanly so we verify re-init failure also clears old state
    vim_opts = FailingOptions({"title": False, "titlestring": "orig-title"})
    file_buf = MockBuffer(number=1, name="/work/my-proj/app.py")
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim.current, "buffer", file_buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/my-proj"),
    ):
        res = title.initialize_terminal_title({"manage_terminal_title": True})
        assert res is False
        assert title.is_active() is False
        assert title._PROJECT_ROOT is None
        assert title._PROJECT_NAME is None
        assert title._ORIG_TITLE_SAVED is False
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        assert "unlet! g:_vimini_orig_title_saved" in cmds

    # Previously active, then re-initialized with root "/" (empty project_name)
    normal_opts = {"title": False, "titlestring": "orig-title"}
    with (
        patch.object(vim, "options", normal_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim.current, "buffer", file_buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/my-proj"),
    ):
        assert title.initialize_terminal_title({"manage_terminal_title": True}) is True
        assert title.is_active() is True
        mock_cmd.reset_mock()

        with patch("vimini.title.get_git_repo_root", return_value="/"):
            res = title.initialize_terminal_title({"manage_terminal_title": True})
            assert res is False
            assert title.is_active() is False
            assert title._PROJECT_ROOT is None
            assert title._PROJECT_NAME is None
            assert normal_opts["title"] is False
            assert normal_opts["titlestring"] == "orig-title"


def test_title_escapes_percent_and_control_chars():
    import vim
    from vimini import title

    vim_opts = {}
    weird_buf = MockBuffer(number=1, name="/work/proj%1/bad%{system('id')}\x1b.py")
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command"),
        patch.object(vim.current, "buffer", weird_buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/proj%1"),
    ):
        assert title.initialize_terminal_title({"manage_terminal_title": True}) is True
        ts = vim_opts["titlestring"]
        assert "\x1b" not in ts
        assert "proj%%1" in ts
        assert "%%{system('id')}" in ts


def test_dialog_notification_prepends_red_dot_and_clears():
    import vim
    from vimini import title

    vim_opts = {}
    buf = MockBuffer(number=1, name="/work/vimini/chat.py")
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim.current, "buffer", buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        assert vim_opts["titlestring"] == "vimini: chat.py"

        title.set_dialog_notification()
        assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: chat.py"

        # Switching buffers while dialog notification is active keeps the red dot
        chat_buf = MockBuffer(
            number=2, name="[1] Vimini Chat", options={"buftype": "nofile"}
        )
        with patch.object(vim.current, "buffer", chat_buf):
            title.update_title()
            assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Chat"

            mock_cmd.reset_mock()
            title.clear_dialog_notification()
            assert vim_opts["titlestring"] == "vimini: Chat"
            # Forced redraw ensures async clears push title to terminal immediately
            assert any(c.args[0] == "redraw!" for c in mock_cmd.call_args_list)


def test_concurrent_chat_dialog_notifications_preserve_indicator_until_all_cleared():
    import vim
    from vimini import chat, title
    from vimini.handler import register_handler, unregister_handler

    vim_opts = {}
    chat_a_buf = MockBuffer(
        number=10,
        name="[1] Vimini Chat",
        options={"buftype": "nofile"},
        vars_dict={"vimini_job_id": "1", "vimini_project_root": "/work/vimini"},
    )
    chat_b_buf = MockBuffer(
        number=11,
        name="[2] Vimini Chat",
        options={"buftype": "nofile"},
        vars_dict={"vimini_job_id": "2", "vimini_project_root": "/work/vimini"},
    )
    h_a = chat.ChatChannelHandler("1", buffer=chat_a_buf)
    h_b = chat.ChatChannelHandler("2", buffer=chat_b_buf)
    register_handler("1", h_a)
    register_handler("2", h_b)

    try:
        with (
            patch.object(vim, "options", vim_opts),
            patch.object(vim, "eval", side_effect=_make_eval_stub()),
            patch.object(vim, "command"),
            patch.object(vim, "buffers", [chat_a_buf, chat_b_buf]),
            patch.object(vim.current, "buffer", chat_a_buf),
            patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
            patch("vimini.chat.notify_chat_user"),
            patch("vimini.util.prompt_popup_choice", return_value="y"),
        ):
            title.initialize_terminal_title({"manage_terminal_title": True})
            assert vim_opts["titlestring"] == "vimini: Chat"

            # Chat A starts an inline request
            h_a.start_inline_request(
                chat_a_buf,
                "Allow Chat A? [y/n]",
                {"y": True, "n": False},
                lambda _k, _v: None,
                project_root="/work/vimini",
            )
            assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Chat"

            # Chat B triggers and resolves a popup request: Chat A is still pending!
            assert chat._request_tool_permission("2", "test_code", "pytest") is True
            assert title.has_active_notification() is True
            assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Chat"

            # Chat B triggers and resolves an inline request: Chat A is still pending!
            h_b.start_inline_request(
                chat_b_buf,
                "Allow Chat B? [y/n]",
                {"y": True, "n": False},
                lambda _k, _v: None,
                project_root="/work/vimini",
            )
            chat._handle_inline_response(11, "y")
            assert title.has_active_notification() is True
            assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Chat"

            # Now Chat A resolves its inline request -> indicator clears
            chat._handle_inline_response(10, "y")
            assert title.has_active_notification() is False
            assert vim_opts["titlestring"] == "vimini: Chat"
    finally:
        unregister_handler("1")
        unregister_handler("2")


def test_popup_dialog_sets_and_clears_title_notification():
    import vim
    from vimini import chat, title

    vim_opts = {}
    buf = MockBuffer(number=1, name="/work/vimini/app.py")
    observed_during_popup = []

    def fake_prompt_popup(*args, **kwargs):
        observed_during_popup.append(vim_opts.get("titlestring"))
        return "y"

    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command"),
        patch.object(vim.current, "buffer", buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
        patch("vimini.chat.notify_chat_user"),
        patch("vimini.util.prompt_popup_choice", side_effect=fake_prompt_popup),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        assert vim_opts["titlestring"] == "vimini: app.py"

        res = chat._request_tool_permission("1", "test_code", "pytest")
        assert res is True
        assert observed_during_popup == [f"{title.NOTIFICATION_DOT} vimini: app.py"]
        assert vim_opts["titlestring"] == "vimini: app.py"


def test_inline_dialog_sets_and_clears_title_notification_on_answer():
    import vim
    from vimini import chat, title
    from vimini.handler import register_handler, unregister_handler

    vim_opts = {}
    chat_buf = MockBuffer(
        number=10,
        name="[1] Vimini Chat",
        options={"buftype": "nofile"},
        vars_dict={"vimini_job_id": "1", "vimini_project_root": "/work/vimini"},
    )
    h = chat.ChatChannelHandler("1", buffer=chat_buf)
    register_handler("1", h)
    answered_titles = []

    try:
        with (
            patch.object(vim, "options", vim_opts),
            patch.object(vim, "eval", side_effect=_make_eval_stub()),
            patch.object(vim, "command"),
            patch.object(vim, "buffers", [chat_buf]),
            patch.object(vim.current, "buffer", chat_buf),
            patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
            patch("vimini.chat.notify_chat_user"),
        ):
            title.initialize_terminal_title({"manage_terminal_title": True})
            assert vim_opts["titlestring"] == "vimini: Chat"

            def on_answer(_key, _val):
                # Cleared BEFORE on_answer runs so chained notifications work cleanly
                answered_titles.append(vim_opts["titlestring"])

            h.start_inline_request(
                chat_buf,
                "Allow execution? [y/n]",
                {"y": True, "n": False},
                on_answer,
                project_root="/work/vimini",
            )
            assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Chat"

            chat._handle_inline_response(10, "y")
            assert answered_titles == ["vimini: Chat"]
            assert vim_opts["titlestring"] == "vimini: Chat"
    finally:
        unregister_handler("1")


def test_buffer_notification_unfocused_clears_on_focus():
    import vim
    from vimini import title

    vim_opts = {}
    cur_buf = MockBuffer(number=1, name="/work/vimini/main.py")
    patch_buf = MockBuffer(
        number=5,
        name="[1] Vimini Code",
        options={"buftype": "nofile"},
        vars_dict={"vimini_is_chat_patch": 1},
    )

    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub(has_key_input_pre=1)),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim, "buffers", [cur_buf, patch_buf]),
        patch.object(vim.current, "buffer", cur_buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        mock_cmd.reset_mock()

        # Buffer 5 is NOT the current buffer (current is 1)
        title.set_buffer_notification(5)
        assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: main.py"
        assert any(c.args[0] == "redraw!" for c in mock_cmd.call_args_list)
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        assert any("BufEnter,WinEnter <buffer=5>" in c for c in cmds)
        assert not any("KeyInputPre" in c for c in cmds)

        # Focus moves into buffer 5
        with patch.object(vim.current, "buffer", patch_buf):
            title.on_buffer_focus(5)
            assert vim_opts["titlestring"] == "vimini: Patch"
            assert not title.has_active_notification()


def test_buffer_notification_started_focused_clears_on_keypress_with_keyinputpre():
    import vim
    from vimini import title

    vim_opts = {}
    patch_buf = MockBuffer(
        number=5,
        name="[1] Vimini Code",
        options={"buftype": "nofile"},
        vars_dict={"vimini_is_chat_patch": 1},
    )
    other_buf = MockBuffer(number=1, name="/work/vimini/main.py")
    mock_win = MagicMock()
    mock_win.cursor = (1, 0)

    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub(has_key_input_pre=1)),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim.current, "buffer", patch_buf),
        patch.object(vim.current, "window", mock_win),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        mock_cmd.reset_mock()

        # Buffer 5 starts with focus
        title.set_buffer_notification(5)
        assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Patch"
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        assert any("KeyInputPre *" in c for c in cmds)
        assert "redraw!" in cmds

        # Synthetic/internal Vim pseudo-keys (e.g. <Ignore> injected after a
        # channel callback) must NOT clear the notification
        for synthetic_key in (
            "",
            "<Ignore>",
            "<CursorHold>",
            "<FocusLost>",
            "<FocusGained>",
            "<MouseMove>",
        ):
            title.on_buffer_key_press(5, key=synthetic_key)
            assert title.has_active_notification()
            assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Patch"

        # Reading synthetic v:char via vim.eval also preserves the notification
        def eval_ignore(expr):
            if expr == "exists('v:char')":
                return 1
            if expr == "keytrans(v:char)":
                return "<Ignore>"
            return _make_eval_stub(has_key_input_pre=1)(expr)

        with patch.object(vim, "eval", side_effect=eval_ignore):
            title.on_buffer_key_press(5)
            assert title.has_active_notification()

        # Key pressed in another buffer does NOT clear buffer 5's notification
        with patch.object(vim.current, "buffer", other_buf):
            title.on_buffer_key_press(5, key="j")
            assert title.has_active_notification()

        # Key pressed while in buffer 5 clears it immediately
        title.on_buffer_key_press(5, key="j")
        assert not title.has_active_notification()
        assert vim_opts["titlestring"] == "vimini: Patch"


def test_buffer_notification_started_focused_fallback_without_keyinputpre():
    import vim
    from vimini import title

    vim_opts = {}
    commit_buf = MockBuffer(
        number=7,
        name="/tmp/abc.gitcommit",
        vars_dict={"vimini_commit_tmp_file": "/tmp/abc.gitcommit"},
    )
    mock_win = MagicMock()
    mock_win.cursor = (1, 0)

    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub(has_key_input_pre=0)),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim.current, "buffer", commit_buf),
        patch.object(vim.current, "window", mock_win),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        mock_cmd.reset_mock()

        title.set_buffer_notification(7)
        assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Commit"
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        assert any("InsertEnter,TextChanged,TextChangedI <buffer=7>" in c for c in cmds)
        assert any("CmdlineEnter *" in c for c in cmds)
        assert any("CursorMoved,CursorMovedI <buffer=7>" in c for c in cmds)

        # Spurious CursorMoved at initial cursor (1, 0) does NOT clear
        title.on_buffer_cursor_moved(7)
        assert title.has_active_notification()
        assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Commit"

        # Real cursor movement clears it
        mock_win.cursor = (2, 0)
        title.on_buffer_cursor_moved(7)
        assert not title.has_active_notification()
        assert vim_opts["titlestring"] == "vimini: Commit"


def test_buffer_notification_started_focused_leave_transitions_to_focus_clear():
    import vim
    from vimini import title

    vim_opts = {}
    patch_buf = MockBuffer(
        number=5,
        name="[1] Vimini Code",
        options={"buftype": "nofile"},
        vars_dict={"vimini_is_chat_patch": 1},
    )
    mock_win = MagicMock()
    mock_win.cursor = (1, 0)

    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub(has_key_input_pre=1)),
        patch.object(vim, "command") as mock_cmd,
        patch.object(vim.current, "buffer", patch_buf),
        patch.object(vim.current, "window", mock_win),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        title.set_buffer_notification(5)
        mock_cmd.reset_mock()

        # Leaving buffer without a keypress transitions to waiting for focus
        title.on_buffer_leave(5)
        assert title.has_active_notification()
        cmds = [c.args[0] for c in mock_cmd.call_args_list]
        assert any("BufEnter,WinEnter <buffer=5>" in c for c in cmds)

        # Returning focus clears notification
        title.on_buffer_focus(5)
        assert not title.has_active_notification()
        assert vim_opts["titlestring"] == "vimini: Patch"


def test_open_patch_and_commit_buffers_trigger_title_buffer_notification(tmp_path):
    import vim
    from vimini import chat, title

    diff_file = tmp_path / "change.diff"
    diff_file.write_text(
        "--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-old\n+new\n", encoding="utf-8"
    )
    patch_buf = MockBuffer(
        number=12, name="[1] Vimini Code", options={"buftype": "nofile"}
    )
    vim_opts = {}
    mock_win = MagicMock()
    mock_win.cursor = (1, 0)

    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command"),
        patch.object(vim.current, "buffer", patch_buf),
        patch.object(vim.current, "window", mock_win),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
        patch("vimini.util.new_split"),
        patch("vimini.util.display_message"),
        patch("vimini.chat.notify_chat_user"),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        chat._open_patch_buffer(str(diff_file), "1", project_root="/work/vimini")
        assert 12 in title._BUFFER_NOTIFICATIONS
        assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Patch"
        title.on_buffer_key_press(12)
        assert vim_opts["titlestring"] == "vimini: Patch"

    # Commit buffer opened via ChatChannelHandler
    commit_buf = MockBuffer(
        number=15,
        name="/tmp/msg.gitcommit",
        vars_dict={"vimini_commit_tmp_file": "/tmp/msg.gitcommit"},
    )
    chat_buf = MockBuffer(
        number=10,
        name="[1] Vimini Chat",
        options={"buftype": "nofile"},
        vars_dict={"vimini_job_id": "1", "vimini_project_root": "/work/vimini"},
    )
    h = chat.ChatChannelHandler("1", buffer=chat_buf)

    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command"),
        patch.object(vim, "buffers", [chat_buf, commit_buf]),
        patch.object(vim.current, "buffer", commit_buf),
        patch.object(vim.current, "window", mock_win),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
        patch("vimini.commit.open_commit_buffer", return_value="/tmp/msg.gitcommit"),
        patch("vimini.chat.notify_chat_user"),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        h._open_commit_buffer_for_ctx(
            "Test subject", "Test body", {"repo_path": "/work/vimini"}
        )
        assert 15 in title._BUFFER_NOTIFICATIONS
        assert vim_opts["titlestring"] == f"{title.NOTIFICATION_DOT} vimini: Commit"
        title.on_buffer_key_press(15)
        assert vim_opts["titlestring"] == "vimini: Commit"


def test_show_diff_and_config_editors_update_title_after_setting_buf_metadata(tmp_path):
    import subprocess
    import vim
    from vimini import code, config, title

    vim_opts = {}
    diff_buf = MockBuffer(number=20, name="Git Diff")

    def fake_diff_cmd(cmd):
        if "buftype=nofile" in cmd:
            diff_buf.options["buftype"] = "nofile"

    fake_proc = subprocess.CompletedProcess(
        args=["git", "diff"], returncode=0, stdout="diff --git a/x b/x\n", stderr=""
    )
    with (
        patch.object(vim, "options", vim_opts),
        patch.object(vim, "eval", side_effect=_make_eval_stub()),
        patch.object(vim, "command", side_effect=fake_diff_cmd),
        patch.object(vim.current, "buffer", diff_buf),
        patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
        patch("vimini.util.get_git_repo_root", return_value="/work/vimini"),
        patch("vimini.util.new_split"),
        patch("vimini.util.display_message"),
        patch("subprocess.run", return_value=fake_proc),
    ):
        title.initialize_terminal_title({"manage_terminal_title": True})
        code.show_diff()
        assert vim_opts["titlestring"] == "vimini: Diff"

    # Temp-file JSON editor in config.py updates title to "Config" after setting vars
    tmp_file = tmp_path / "tmp_edit.config"
    tmp_file.write_text('{"command": "pytest", "description": "tests"}\n')
    json_buf = MockBuffer(number=21, name=str(tmp_file))
    mock_win = MagicMock()
    mock_win.cursor = (1, 0)

    config._JSON_EDITOR_STATE = {
        "key": "test-command",
        "tmp_filename": str(tmp_file),
        "config_buf_nr": 2,
        "config_line_num": 1,
        "config_col": 1,
    }
    try:
        with (
            patch.object(vim, "options", vim_opts),
            patch.object(vim, "eval", side_effect=_make_eval_stub()),
            patch.object(vim, "command"),
            patch.object(vim.current, "buffer", json_buf),
            patch.object(vim.current, "window", mock_win),
            patch("vimini.title.get_git_repo_root", return_value="/work/vimini"),
            patch("vimini.util.new_split"),
        ):
            title.initialize_terminal_title({"manage_terminal_title": True})
            # Before vars are set, title would be the temp filename
            assert vim_opts["titlestring"] == "vimini: tmp_edit.config"
            config.reopen_json_editor()
            assert vim_opts["titlestring"] == "vimini: Config"
    finally:
        config._JSON_EDITOR_STATE = {}
