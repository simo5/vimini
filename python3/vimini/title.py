import json
import os
import re
import vim

from vimini import util
from vimini.common.config import get_global_manage_terminal_title
from vimini.common.sanitize import sanitize_single_line
from vimini.common.util import get_git_repo_root

NOTIFICATION_DOT = "\u2757"
NOTIFICATION_PREFIX = f"{NOTIFICATION_DOT} "

_TITLE_AUGROUP = "vimini_terminal_title"
_NOTIFY_AUGROUP_PREFIX = "vimini_title_notify_"
_DEFAULT_DIALOG_KEY = "__default__"

_ACTIVE = False
_PROJECT_ROOT = None
_PROJECT_NAME = None
_DIALOG_NOTIFICATIONS = set()
_BUFFER_NOTIFICATIONS = {}  # buf_num -> {"started_focused": bool, "initial_cursor": tuple | None}

_ORIG_TITLE_SAVED = False
_ORIG_TITLE = None
_ORIG_TITLESTRING = None

_EXACT_VIMINI_BUFFER_LABELS = {
    "ViminiGlobalConfig": "Global Config",
    "ViminiProjectConfig": "Config",
    "ViminiContextFiles": "Context Files",
    "Vimini Files": "Files",
    "ViminiModels": "Models",
    "ViminiRipGrep": "RipGrep",
    "Vimini Status": "Status",
    "Vimini Help": "Help",
}

_JOB_PREFIX_RE = re.compile(r"^\[[^\]]+\]\s+")
_TRAILING_STATUS_RE = re.compile(
    r"(?:\s+-\s+\[(?:Processing\.\.\.|Action Required)\]|\s*\[->G[^\]]*\]|\s*\[G<-[^\]]*\])+$"
)
_IGNORED_KEY_NAMES = frozenset(
    {
        "",
        "<Ignore>",
        "<Nop>",
        "<CursorHold>",
        "<FocusGained>",
        "<FocusLost>",
        "<MouseMove>",
        "<Plug>",
        "<SNR>",
        "<SID>",
        "<CSI>",
        "<xCSI>",
        "<Cmd>",
        "<ScriptCmd>",
        "<LuaCmd>",
    }
)


def _eval_int(expr, default=0):
    try:
        val = vim.eval(expr)
        if isinstance(val, (bytes, bytearray)):
            val = util.to_str(val)
        if isinstance(val, bool):
            return int(val)
        if isinstance(val, (int, str)):
            return int(val)
        return default
    except Exception:
        return default


def _vim_has_title():
    return _eval_int("has('title')", default=0) == 1


def _vim_has_event(event_name):
    return _eval_int(f"exists('##{event_name}')", default=0) == 1


def _has_saved_original_title():
    if _ORIG_TITLE_SAVED:
        return True
    return _eval_int("get(g:, '_vimini_orig_title_saved', 0)", default=0) == 1


def _get_vim_option(name, default=None):
    try:
        return vim.options[name]
    except Exception:
        return default


def _get_buf_var(buf, key):
    if buf is None:
        return None
    try:
        val = buf.vars.get(key)
    except Exception:
        return None
    if val is None:
        return None
    if isinstance(val, (bytes, bytearray)):
        return util.to_str(val)
    return val


def _get_buf_option(buf, key, default=""):
    if buf is None:
        return default
    try:
        val = buf.options[key]
    except Exception:
        return default
    if isinstance(val, (bytes, bytearray)):
        return util.to_str(val)
    return val


def _is_current_buffer(buf_num):
    """Returns True when `buf_num` is the current Vim buffer."""
    try:
        target = int(buf_num)
    except (TypeError, ValueError):
        return False
    try:
        cur_buf = vim.current.buffer
        return cur_buf is not None and int(cur_buf.number) == target
    except Exception:
        return False


def _read_key_input_char():
    """Returns keytrans(v:char) for the current KeyInputPre event, or None."""
    try:
        if _eval_int("exists('v:char')", default=0) != 1:
            return None
        return util.to_str(vim.eval("keytrans(v:char)"))
    except Exception:
        return None


def _is_ignored_key(key):
    """
    Returns True for synthetic/internal Vim pseudo-keys that trigger
    KeyInputPre without a real user keypress (such as <Ignore> injected after
    channel callbacks, <CursorHold>, <FocusGained>/<FocusLost>, <MouseMove>).
    """
    key_str = util.to_str(key)
    if key_str in _IGNORED_KEY_NAMES:
        return True
    if key_str.startswith("<t_") and key_str.endswith(">"):
        return True
    if key_str.startswith("<80>"):
        return True
    return False


def _escape_titlestring(text):
    """Sanitizes control characters and escapes '%' for Vim's 'titlestring'."""
    cleaned = sanitize_single_line(text, max_length=256)
    return cleaned.replace("%", "%%")


def _save_original_title_settings():
    global _ORIG_TITLE_SAVED, _ORIG_TITLE, _ORIG_TITLESTRING
    if _eval_int("get(g:, '_vimini_orig_title_saved', 0)", default=0) == 1:
        _ORIG_TITLE_SAVED = True
        _ORIG_TITLE = bool(_eval_int("get(g:, '_vimini_orig_title', 0)", default=0))
        try:
            _ORIG_TITLESTRING = util.to_str(
                vim.eval("get(g:, '_vimini_orig_titlestring', '')")
            )
        except Exception:
            _ORIG_TITLESTRING = ""
        return

    if _ORIG_TITLE_SAVED:
        return

    orig_title = bool(_get_vim_option("title", False))
    orig_titlestring = util.to_str(_get_vim_option("titlestring", "") or "")
    _ORIG_TITLE = orig_title
    _ORIG_TITLESTRING = orig_titlestring
    _ORIG_TITLE_SAVED = True

    try:
        vim.command("let g:_vimini_orig_title_saved = 1")
        vim.command(f"let g:_vimini_orig_title = {1 if orig_title else 0}")
        vim.command(
            f"let g:_vimini_orig_titlestring = {json.dumps(orig_titlestring, ensure_ascii=False)}"
        )
    except Exception:
        pass


def _restore_original_title_settings():
    global _ORIG_TITLE_SAVED, _ORIG_TITLE, _ORIG_TITLESTRING
    saved = _ORIG_TITLE_SAVED
    orig_title = _ORIG_TITLE
    orig_titlestring = _ORIG_TITLESTRING

    if not saved:
        if _eval_int("get(g:, '_vimini_orig_title_saved', 0)", default=0) == 1:
            saved = True
            orig_title = bool(_eval_int("get(g:, '_vimini_orig_title', 0)", default=0))
            try:
                orig_titlestring = util.to_str(
                    vim.eval("get(g:, '_vimini_orig_titlestring', '')")
                )
            except Exception:
                orig_titlestring = ""

    if not saved:
        return

    try:
        vim.options["titlestring"] = orig_titlestring or ""
        vim.options["title"] = bool(orig_title)
    except Exception as e:
        util.log_info(f"Failed to restore original terminal title settings: {e}")

    _ORIG_TITLE_SAVED = False
    _ORIG_TITLE = None
    _ORIG_TITLESTRING = None
    try:
        vim.command("unlet! g:_vimini_orig_title_saved")
        vim.command("unlet! g:_vimini_orig_title")
        vim.command("unlet! g:_vimini_orig_titlestring")
    except Exception:
        pass


def _install_title_autocmds():
    try:
        vim.command(f"augroup {_TITLE_AUGROUP}")
        vim.command("autocmd!")
        vim.command(
            "autocmd VimEnter,BufEnter,WinEnter,BufFilePost * "
            "py3 from vimini import title; title.update_title()"
        )
        if _vim_has_event("OptionSet"):
            vim.command(
                "autocmd OptionSet buftype "
                "py3 from vimini import title; title.update_title()"
            )
        vim.command("augroup END")
    except Exception as e:
        util.log_info(f"Failed to install terminal title autocmds: {e}")


def _clear_title_autocmds():
    try:
        vim.command(f"augroup {_TITLE_AUGROUP}")
        vim.command("autocmd!")
        vim.command("augroup END")
    except Exception as e:
        util.log_info(f"Failed to clear terminal title autocmds: {e}")


def _clear_notify_augroup(buf_num):
    group = f"{_NOTIFY_AUGROUP_PREFIX}{int(buf_num)}"
    try:
        vim.command(f"augroup {group}")
        vim.command("autocmd!")
        vim.command("augroup END")
    except Exception as e:
        util.log_info(f"Failed to clear notification augroup '{group}': {e}")


def _install_buffer_notification_autocmds(buf_num, started_focused):
    buf_num = int(buf_num)
    group = f"{_NOTIFY_AUGROUP_PREFIX}{buf_num}"
    try:
        vim.command(f"augroup {group}")
        vim.command("autocmd!")
        vim.command(
            f"autocmd BufUnload,BufWipeout <buffer={buf_num}> "
            f"py3 from vimini import title; title.clear_buffer_notification({buf_num})"
        )
        if started_focused:
            vim.command(
                f"autocmd BufLeave <buffer={buf_num}> "
                f"py3 from vimini import title; title.on_buffer_leave({buf_num})"
            )
            if _vim_has_event("KeyInputPre"):
                vim.command(
                    f"autocmd KeyInputPre * "
                    f"py3 from vimini import title; title.on_buffer_key_press({buf_num})"
                )
            else:
                vim.command(
                    f"autocmd InsertEnter,TextChanged,TextChangedI <buffer={buf_num}> "
                    f"py3 from vimini import title; title.on_buffer_interaction({buf_num})"
                )
                vim.command(
                    f"autocmd CmdlineEnter * "
                    f"py3 from vimini import title; title.on_buffer_interaction({buf_num})"
                )
                vim.command(
                    f"autocmd CursorMoved,CursorMovedI <buffer={buf_num}> "
                    f"py3 from vimini import title; title.on_buffer_cursor_moved({buf_num})"
                )
                if _vim_has_event("ModeChanged"):
                    vim.command(
                        f"autocmd ModeChanged * "
                        f"py3 from vimini import title; title.on_buffer_interaction({buf_num})"
                    )
        else:
            vim.command(
                f"autocmd BufEnter,WinEnter <buffer={buf_num}> "
                f"py3 from vimini import title; title.on_buffer_focus({buf_num})"
            )
        vim.command("augroup END")
    except Exception as e:
        util.log_info(
            f"Failed to install buffer notification autocmds for buffer {buf_num}: {e}"
        )


def get_buffer_label(buf=None):
    """
    Returns the short display label for a buffer:
      - Short friendly names for Vimini buffers (e.g. 'Chat', 'Patch', 'Commit')
      - File basename for regular file buffers
      - Empty string for unnamed non-Vimini buffers
    """
    if buf is None:
        try:
            buf = vim.current.buffer
        except Exception:
            return ""
    if buf is None:
        return ""

    if _get_buf_var(buf, "vimini_commit_tmp_file"):
        return "Commit"
    if _get_buf_var(buf, "vimini_is_chat_patch"):
        return "Patch"
    if _get_buf_var(buf, "vimini_prompt_req_id"):
        return "Chat"
    if _get_buf_var(buf, "vimini_config_key") or _get_buf_var(
        buf, "vimini_config_tmp_file"
    ):
        return "Config"
    if _get_buf_var(buf, "vimini_global_config_path"):
        return "Global Config"

    raw_name = util.to_str(getattr(buf, "name", "") or "")
    if not raw_name:
        return ""

    buftype = _get_buf_option(buf, "buftype", "")
    if buftype == "nofile":
        if (
            raw_name.startswith("Vimini File Info:")
            or "/Vimini File Info:" in raw_name
            or (os.sep != "/" and f"{os.sep}Vimini File Info:" in raw_name)
        ):
            return "File Info"

    basename = os.path.basename(raw_name)
    if not basename:
        return ""

    if buftype == "nofile":
        if basename in _EXACT_VIMINI_BUFFER_LABELS:
            return _EXACT_VIMINI_BUFFER_LABELS[basename]
        if basename == "Prompt":
            return "Chat"
        if basename == "Git Diff":
            return "Diff"

        cleaned = _JOB_PREFIX_RE.sub("", basename)
        cleaned = _TRAILING_STATUS_RE.sub("", cleaned).strip()
        if cleaned in _EXACT_VIMINI_BUFFER_LABELS:
            return _EXACT_VIMINI_BUFFER_LABELS[cleaned]
        if cleaned.startswith("Vimini "):
            label = cleaned[len("Vimini ") :].strip()
            if label:
                return label
        if cleaned.startswith("Vimini") and len(cleaned) > len("Vimini"):
            remainder = cleaned[len("Vimini") :].strip()
            if remainder:
                return remainder

    return basename


def has_active_notification():
    return bool(_DIALOG_NOTIFICATIONS or _BUFFER_NOTIFICATIONS)


def format_title(buf=None, project_name=None, notify=None):
    """
    Formats the terminal title string for the current project and buffer,
    prepending the notification indicator when active.
    """
    proj = project_name if project_name is not None else _PROJECT_NAME
    if not proj:
        return ""
    label = get_buffer_label(buf)
    base = f"{proj}: {label}" if label else proj
    show_notify = has_active_notification() if notify is None else bool(notify)
    if show_notify:
        base = f"{NOTIFICATION_PREFIX}{base}"
    return _escape_titlestring(base)


def update_title(buf=None, force=False):
    """
    Updates Vim's 'titlestring' if terminal title management is active.

    Vim only pushes 'titlestring' to the terminal during a redraw, so writing
    the option is not enough when no redraw follows (as happens for the
    notification paths, which run after the last redraw of the triggering
    event). When `force` is true a full redraw is requested so the new title is
    applied immediately, even when Vim considers the screen already up to date.
    """
    if not _ACTIVE or not _PROJECT_NAME:
        return
    try:
        new_title = format_title(buf=buf)
        if new_title:
            vim.options["titlestring"] = new_title
            if force:
                vim.command("redraw!")
    except Exception as e:
        util.log_info(f"Failed to update terminal title: {e}")


def is_active():
    return _ACTIVE


def disable_terminal_title():
    """
    Disables terminal title management, clears all notification state and
    autocmds, and restores the user's original title settings if saved.
    """
    global _ACTIVE, _PROJECT_ROOT, _PROJECT_NAME
    was_active = _ACTIVE
    had_saved = _has_saved_original_title()
    _ACTIVE = False
    _PROJECT_ROOT = None
    _PROJECT_NAME = None
    _DIALOG_NOTIFICATIONS.clear()

    for buf_num in list(_BUFFER_NOTIFICATIONS.keys()):
        _BUFFER_NOTIFICATIONS.pop(buf_num, None)
        _clear_notify_augroup(buf_num)

    if was_active or had_saved:
        _clear_title_autocmds()
        _restore_original_title_settings()


def initialize_terminal_title(config=None, start_dir=None):
    """
    Initializes terminal title management if 'manage_terminal_title' is enabled
    in global configuration AND a project root (git repository) can be found.
    Outside a project root (e.g. PWD=/etc), leaves user title settings untouched.
    """
    global _ACTIVE, _PROJECT_ROOT, _PROJECT_NAME
    if not get_global_manage_terminal_title(config):
        disable_terminal_title()
        return False

    if not _vim_has_title():
        util.log_info("Terminal title management skipped: Vim lacks +title support.")
        disable_terminal_title()
        return False

    project_root = get_git_repo_root(start_dir)
    if not project_root:
        util.log_info(
            "Terminal title management skipped: no project root found for current directory."
        )
        disable_terminal_title()
        return False

    normalized_root = project_root.rstrip(os.sep)
    if os.altsep:
        normalized_root = normalized_root.rstrip(os.altsep)
    project_name = os.path.basename(normalized_root)
    if not project_name:
        disable_terminal_title()
        return False

    _save_original_title_settings()

    try:
        vim.options["title"] = True
    except Exception as e:
        util.log_info(f"Failed to enable Vim 'title' option: {e}")
        disable_terminal_title()
        return False

    _PROJECT_ROOT = project_root
    _PROJECT_NAME = project_name
    _ACTIVE = True

    _install_title_autocmds()
    update_title()
    return True


def configure_from_global_config(config=None, start_dir=None):
    """Applies runtime changes when global configuration is updated."""
    return initialize_terminal_title(config=config, start_dir=start_dir)


def set_dialog_notification(key=None):
    """Marks a dialog (popup or inline) notification active in the terminal title."""
    if not _ACTIVE:
        return
    token = _DEFAULT_DIALOG_KEY if key is None else key
    _DIALOG_NOTIFICATIONS.add(token)
    # Forced: the caller may not redraw again before waiting for user input.
    update_title(force=True)


def clear_dialog_notification(key=None):
    """Clears a dialog notification key and updates the title when none remain."""
    token = _DEFAULT_DIALOG_KEY if key is None else key
    if token not in _DIALOG_NOTIFICATIONS:
        return
    _DIALOG_NOTIFICATIONS.discard(token)
    if not has_active_notification():
        # Forced: may be invoked from an async channel callback while unfocused.
        update_title(force=True)


def set_buffer_notification(buf_num):
    """
    Marks a new-buffer notification active in the terminal title.
    - If `buf_num` does not currently have focus, clears as soon as focus moves
      into `buf_num`.
    - If `buf_num` already starts with focus, clears as soon as the user presses
      any key in `buf_num`.
    """
    if not _ACTIVE or buf_num is None:
        return
    try:
        buf_num = int(buf_num)
    except (TypeError, ValueError):
        return

    started_focused = _is_current_buffer(buf_num)
    initial_cursor = None
    if started_focused:
        try:
            initial_cursor = tuple(vim.current.window.cursor)
        except Exception:
            initial_cursor = None

    _BUFFER_NOTIFICATIONS[buf_num] = {
        "started_focused": started_focused,
        "initial_cursor": initial_cursor,
    }
    _install_buffer_notification_autocmds(buf_num, started_focused)
    # Forced: notify after the buffer was opened and already redrawn.
    update_title(force=True)


def clear_buffer_notification(buf_num):
    """Clears a pending buffer notification and its autocmds."""
    try:
        buf_num = int(buf_num)
    except (TypeError, ValueError):
        return
    existed = _BUFFER_NOTIFICATIONS.pop(buf_num, None) is not None
    _clear_notify_augroup(buf_num)
    if existed:
        update_title()


def on_buffer_focus(buf_num):
    """Called on BufEnter/WinEnter for a buffer that opened without focus."""
    try:
        buf_num = int(buf_num)
    except (TypeError, ValueError):
        return
    if buf_num not in _BUFFER_NOTIFICATIONS:
        _clear_notify_augroup(buf_num)
        return
    clear_buffer_notification(buf_num)


def on_buffer_key_press(buf_num, key=None):
    """Called on KeyInputPre when a focused buffer awaits a real user keypress."""
    try:
        buf_num = int(buf_num)
    except (TypeError, ValueError):
        return
    if buf_num not in _BUFFER_NOTIFICATIONS:
        _clear_notify_augroup(buf_num)
        return
    if key is None:
        key = _read_key_input_char()
    if key is not None and _is_ignored_key(key):
        return
    if _is_current_buffer(buf_num):
        clear_buffer_notification(buf_num)


def on_buffer_interaction(buf_num):
    """Called on InsertEnter/TextChanged/CmdlineEnter/ModeChanged fallback events."""
    try:
        buf_num = int(buf_num)
    except (TypeError, ValueError):
        return
    if buf_num not in _BUFFER_NOTIFICATIONS:
        _clear_notify_augroup(buf_num)
        return
    if _is_current_buffer(buf_num):
        clear_buffer_notification(buf_num)


def on_buffer_cursor_moved(buf_num):
    """
    Called on CursorMoved/CursorMovedI fallback events when KeyInputPre is
    unavailable. Ignores a spurious initial CursorMoved at the initial cursor
    position before the user has pressed any key.
    """
    try:
        buf_num = int(buf_num)
    except (TypeError, ValueError):
        return
    info = _BUFFER_NOTIFICATIONS.get(buf_num)
    if info is None:
        _clear_notify_augroup(buf_num)
        return
    initial_cursor = info.get("initial_cursor")
    try:
        cur_cursor = tuple(vim.current.window.cursor)
    except Exception:
        cur_cursor = None
    if initial_cursor is not None and cur_cursor == initial_cursor:
        return
    clear_buffer_notification(buf_num)


def on_buffer_leave(buf_num):
    """
    If a buffer that started with focus loses focus before any key was pressed
    (e.g. via mouse click or programmatic switch), transition to clearing the
    notification as soon as focus returns to that buffer.
    """
    try:
        buf_num = int(buf_num)
    except (TypeError, ValueError):
        return
    info = _BUFFER_NOTIFICATIONS.get(buf_num)
    if info is None:
        _clear_notify_augroup(buf_num)
        return
    if info.get("started_focused"):
        info["started_focused"] = False
        _install_buffer_notification_autocmds(buf_num, started_focused=False)
