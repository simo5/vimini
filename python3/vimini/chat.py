import vim
import json
import subprocess
import os
from vimini import util, context, commit, title
from vimini.handler import (
    StreamBufferHandler,
    register_handler,
    unregister_handler,
    get_handler,
    T_PREFIX,
)
from vimini.common.config import (
    CHAT_INTERACTION_CHOICES,
    CHAT_NOTIFICATION_CHOICES,
    get_global_chat_interaction,
    get_global_chat_notification,
)
from vimini.common.util import (
    get_project_config,
    get_project_tool_config,
    get_web_fetch_permission,
    validate_tool_call,
)
from vimini.common.sanitize import (
    MAX_COMMIT_SUBJECT_LENGTH,
    MAX_DISPLAY_LINE_LENGTH,
    sanitize_commit_subject,
    sanitize_single_line,
)
from vimini.code import _DIFF_SEPARATOR, _process_x_diff_chunks
from vimini.notify import notify_chat_user

WAITING_MSG = "Waiting for prompt (p: prompt, c: commit)"
WELCOME_MSG = f"Welcome to Vimini! {WAITING_MSG}"
HINT_MSG = "Press <Esc><CR> or <C-s> to submit prompt"
COMMIT_HINT_MSG = (
    "Commit mode (optional: -a amend, -r regenerate, -n no trailer, or instructions). "
    "Press <Esc><CR> or <C-s> to submit"
)
DENIAL_PREFIX = "Patch denied: "
COMMIT_DENIAL_PREFIX = "Commit denied: "
MAX_CHAT_COMMIT_DIFF_CHARS = 32768

Q_prefix = "< "
A_prefix = "> "
T_prefix = T_PREFIX
AGENT_REQUEST_PREFIX = "Agent Request: "

_LOGGED_INVALID_PROJECT_OVERRIDES = set()


def _get_a_prefix():
    model_name = util.get_model_name()
    if model_name:
        return f"{model_name}{A_prefix}"
    return A_prefix


def _to_str(val):
    return util.to_str(val)


def _get_repo_path(buffer=None):
    if buffer is not None:
        raw = buffer.vars.get("vimini_project_root")
        if raw:
            root = _to_str(raw)
            if root:
                return root
    return util.get_git_repo_root()


def _get_project_root(buffer=None):
    return _get_repo_path(buffer) or os.getcwd()


def _commit_permission(project_root=None):
    """Returns normalized commit-permission: 'user-only', 'ask', 'allow', or 'deny'."""
    perm = get_project_config(
        "commit-permission", start_dir=project_root, default="User-Only"
    )
    perm_val = str(perm).strip().lower() if perm else "user-only"
    if perm_val in ("allow", "ask", "deny", "user-only"):
        return perm_val
    return "user-only"


def _get_buffer(buf_num):
    buffer = None
    if vim.current.buffer.number == buf_num:
        buffer = vim.current.buffer
    else:
        for b in vim.buffers:
            if b.number == buf_num:
                buffer = b
                break
    return buffer


def _find_chat_buffer(req_id):
    return util.find_buffer_by_job_id(req_id, name_hint="Vimini Chat")


def _write_to_buffer(buffer, content, clear=False, append_to_last=False):
    util.write_to_buffer(
        buffer,
        content,
        clear=clear,
        append_to_last=append_to_last,
        lock_unmodifiable=True,
        redraw=True,
    )


def _append_block_to_buffer(buffer, lines, trailing_blank=False):
    """
    Appends one or more lines as a visually separated block, ensuring a single
    leading blank line when the buffer's last line is non-empty and avoiding
    duplicate blank lines. Optionally appends a single trailing blank line.
    """
    if buffer is None:
        return
    content_lines = []
    if isinstance(lines, str):
        content_lines = lines.split("\n")
    else:
        for item in lines:
            content_lines.extend(str(item).split("\n"))
    if not content_lines:
        return
    out_lines = []
    if len(buffer) > 0 and str(buffer[-1]) != "":
        out_lines.append("")
    out_lines.extend(content_lines)
    if trailing_blank and out_lines[-1] != "":
        out_lines.append("")
    _write_to_buffer(buffer, out_lines)


def _set_chat_buffer_name(buffer, target_name):
    try:
        buffer.name = target_name
    except Exception:
        # Renaming a buffer in Vim can leave behind an unlisted alternate buffer
        # with the old name, causing E95 when toggling back. Wipe any matching
        # unlisted, hidden alt buffer without a vimini_job_id and retry once.
        try:
            for b in list(vim.buffers):
                if b.number == buffer.number:
                    continue
                if b.name and os.path.basename(b.name) == target_name:
                    if not b.vars.get("vimini_job_id"):
                        if (
                            int(vim.eval(f"buflisted({b.number})")) == 0
                            and int(vim.eval(f"bufwinnr({b.number})")) == -1
                        ):
                            vim.command(f"silent! bwipeout! {b.number}")
            buffer.name = target_name
        except Exception as e:
            util.log_info(f"Error setting chat buffer name '{target_name}': {e}")


def _set_waiting(buffer, waiting):
    if buffer is None:
        return
    try:
        buffer.vars["vimini_waiting"] = bool(waiting)
        req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
        base_name = f"[{req_id}] Vimini Chat" if req_id else "Vimini Chat"
        if waiting:
            _set_chat_buffer_name(buffer, f"{base_name} - [Processing...]")
        else:
            _set_chat_buffer_name(buffer, base_name)
    except Exception as e:
        util.log_info(f"Error setting chat buffer waiting state: {e}")


def _set_action_required(buffer):
    if buffer is None:
        return
    try:
        buffer.vars["vimini_waiting"] = True
        req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
        base_name = f"[{req_id}] Vimini Chat" if req_id else "Vimini Chat"
        _set_chat_buffer_name(buffer, f"{base_name} - [Action Required]")
    except Exception as e:
        util.log_info(f"Error setting chat buffer action required state: {e}")


def _prompt_window_exists(req_id=None):
    for w in vim.windows:
        try:
            if w.buffer.name and os.path.basename(w.buffer.name) == "Prompt":
                if req_id is not None:
                    p_req = _to_str(w.buffer.vars.get("vimini_prompt_req_id", ""))
                    if not p_req or p_req == str(req_id):
                        return True
                else:
                    return True
        except Exception:
            pass
    return False


def _parse_commit_prompt_args(text):
    """
    Parses optional leading commit flags (-a amend, -r regenerate, -n no trailer)
    from commit prompt text. Returns (assistant, regenerate, amend, refinement).
    Raises ValueError if mutually exclusive flags (-a and -r) are combined.
    """
    assistant = True
    regenerate = False
    amend = False
    remaining = (text or "").strip()
    while remaining:
        parts = remaining.split(None, 1)
        token = parts[0]
        if token in ("-a", "-r", "-n"):
            if token == "-a":
                amend = True
            elif token == "-r":
                regenerate = True
            elif token == "-n":
                assistant = False
            remaining = parts[1].lstrip() if len(parts) > 1 else ""
        else:
            break
    if amend and regenerate:
        raise ValueError(
            "Cannot combine -a (amend) and -r (regenerate); "
            "-a already regenerates the commit message."
        )
    return assistant, regenerate, amend, remaining


def _open_prompt_window(req_id, commit_mode=False):
    try:
        chat_buf = _find_chat_buffer(req_id)
        if not chat_buf:
            return

        if vim.current.buffer.number != chat_buf.number:
            return

        for b in vim.buffers:
            if b.name and os.path.basename(b.name) == "Prompt":
                try:
                    vim.command(f"bwipeout! {b.number}")
                except Exception:
                    pass

        vim.command("belowright 5new")
        prompt_buf = vim.current.buffer
        prompt_buf_num = prompt_buf.number

        vim.command("silent! file Prompt")
        prompt_buf.options["buftype"] = "nofile"
        prompt_buf.options["bufhidden"] = "wipe"
        prompt_buf.options["swapfile"] = False
        prompt_buf.options["modifiable"] = True

        prompt_buf.vars["vimini_prompt_req_id"] = req_id
        prompt_buf.vars["vimini_submitting"] = False
        prompt_buf.vars["vimini_is_commit_prompt"] = 1 if commit_mode else 0
        title.update_title(prompt_buf)

        if chat_buf:
            chat_buf.vars["vimini_prompt_buf_num"] = prompt_buf_num

        hint_line = COMMIT_HINT_MSG if commit_mode else HINT_MSG
        prompt_buf[:] = [hint_line, ""]

        util.setup_highlights()
        vim.command("syntax match ViminiPromptHint '^Press .* to submit prompt$'")
        vim.command("syntax match ViminiPromptHint '^Commit mode .* to submit$'")

        # Buffer-local mappings to submit prompt
        vim.command(
            f"nnoremap <buffer><silent> <CR> :py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"inoremap <buffer><silent> <C-s> <Esc>:py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"nnoremap <buffer><silent> <C-s> :py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"inoremap <buffer><silent> <C-x><CR> <Esc>:py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"inoremap <buffer><silent> <C-CR> <Esc>:py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"nnoremap <buffer><silent> <C-CR> :py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )

        vim.command("autocmd BufEnter <buffer> startinsert!")

        vim.current.window.cursor = (2, 0)
        vim.command("startinsert!")
    except Exception as e:
        util.log_info(f"Error opening prompt window: {e}")


def _focus_prompt_window(req_id=None):
    try:
        for w in vim.windows:
            if w.buffer.name and os.path.basename(w.buffer.name) == "Prompt":
                if req_id is not None:
                    p_req = _to_str(w.buffer.vars.get("vimini_prompt_req_id", ""))
                    if p_req and p_req != str(req_id):
                        continue
                vim.current.window = w
                vim.command("startinsert!")
                return True
    except Exception as e:
        util.log_info(f"Error focusing prompt window: {e}")
    return False


def _open_prompt_from_chat(buf_num=None):
    try:
        buffer = _get_buffer(buf_num) if buf_num is not None else vim.current.buffer
        if buffer is None:
            return
        is_waiting = bool(buffer.vars.get("vimini_waiting", False))
        if is_waiting:
            return
        req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
        if not req_id:
            return
        if not _prompt_window_exists(req_id):
            _open_prompt_window(req_id)
        else:
            _focus_prompt_window(req_id)
    except Exception as e:
        util.log_info(f"Error in _open_prompt_from_chat: {e}")


open_prompt_from_chat = _open_prompt_from_chat


def _open_commit_prompt_from_chat(buf_num=None):
    try:
        buffer = _get_buffer(buf_num) if buf_num is not None else vim.current.buffer
        if buffer is None:
            return
        is_waiting = bool(buffer.vars.get("vimini_waiting", False))
        if is_waiting:
            return
        req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
        if not req_id:
            return
        project_root = _get_project_root(buffer)
        perm = _commit_permission(project_root)
        perm_val = perm.strip().lower() if isinstance(perm, str) else "user-only"
        if perm_val == "deny":
            util.display_message(
                "Chat commits are disabled by project configuration (commit-permission = Deny).",
                error=True,
            )
            return
        _open_prompt_window(req_id, commit_mode=True)
    except Exception as e:
        util.log_info(f"Error in _open_commit_prompt_from_chat: {e}")


def _on_chat_buf_enter(buf_num):
    pass


def submit_prompt(prompt_buf_num=None, prompt_text=None):
    try:
        util.log_info(f"Submit prompt {prompt_buf_num}")
        if prompt_buf_num is None:
            prompt_buf = vim.current.buffer
        else:
            prompt_buf = _get_buffer(prompt_buf_num)

        if prompt_buf is None:
            return

        req_id = _to_str(prompt_buf.vars.get("vimini_prompt_req_id", ""))
        is_denial = bool(prompt_buf.vars.get("vimini_is_denial_prompt", 0))
        denial_type = _to_str(prompt_buf.vars.get("vimini_denial_type", "patch"))
        if not denial_type:
            denial_type = "patch"
        is_commit = bool(prompt_buf.vars.get("vimini_is_commit_prompt", 0))
        if is_denial:
            prompt_buf.vars["vimini_denial_handled"] = 1

        chat_buf = _find_chat_buffer(req_id)

        if prompt_text is not None:
            prompt = prompt_text.strip()
        else:
            content = "\n".join(prompt_buf[:])
            lines = [
                l
                for l in content.split("\n")
                if l.strip() not in (HINT_MSG, COMMIT_HINT_MSG)
            ]
            prompt = "\n".join(lines).strip()

        try:
            vim.command("call feedkeys(\"\\<C-\\>\\<C-n>\", 'nx')")
            vim.command("stopinsert")
        except Exception as e:
            util.log_info(f"Error exiting insert mode: {e}")

        try:
            vim.command(f"bwipeout! {prompt_buf.number}")
        except Exception as e:
            util.log_info(f"Error closing prompt buffer: {e}")

        if is_denial:
            feedback = prompt
            denial_prefix = (
                COMMIT_DENIAL_PREFIX if denial_type == "commit" else DENIAL_PREFIX
            )
            if feedback == denial_prefix.strip() or not feedback:
                feedback = None

            if feedback:
                if chat_buf:
                    if len(chat_buf) > 0 and (
                        chat_buf[-1] in (WAITING_MSG, WELCOME_MSG)
                        or "Waiting for prompt" in chat_buf[-1]
                    ):
                        chat_buf.options["modifiable"] = 1
                        try:
                            if len(chat_buf) == 1:
                                chat_buf[:] = []
                            else:
                                del chat_buf[-1]
                        finally:
                            chat_buf.options["modifiable"] = 0

                    h = get_handler(req_id)
                    if isinstance(h, ChatChannelHandler):
                        h.reset_turn_state()

                    lines_to_add = []
                    last_line = chat_buf[-1] if len(chat_buf) > 0 else ""
                    if last_line != "":
                        lines_to_add.append("")
                    for pl in feedback.split("\n"):
                        lines_to_add.append(f"{Q_prefix}{pl}")
                    lines_to_add.append("---")
                    lines_to_add.append(_get_a_prefix())
                    _write_to_buffer(chat_buf, lines_to_add)
                    _set_waiting(chat_buf, True)

                if denial_type == "commit":
                    util.display_message(
                        "Commit refused with feedback. Sending to agent...",
                        history=True,
                    )
                    send_agent_approval(
                        False,
                        req_id,
                        error=feedback,
                        feedback=feedback,
                        allow_commit_retry=True,
                    )
                else:
                    util.display_message(
                        "Patch denied with feedback. Sending to agent...", history=True
                    )
                    send_agent_approval(
                        False, req_id, error=feedback, feedback=feedback
                    )
            else:
                if denial_type == "commit":
                    if chat_buf:
                        _append_block_to_buffer(
                            chat_buf,
                            ["[Commit cancelled by user]"],
                            trailing_blank=True,
                        )
                    util.display_message(
                        "Commit refused without feedback. Canceling operation...",
                        history=True,
                    )
                    send_agent_approval(False, req_id, allow_commit_retry=False)
                else:
                    util.display_message(
                        "Patch denied without feedback. Canceling operation...",
                        history=True,
                    )
                    send_agent_approval(False, req_id)
            return

        if is_commit:
            if chat_buf:
                _send_commit_prompt(prompt, chat_buf)
            return

        if not prompt:
            if chat_buf:
                _open_prompt_window(req_id)
            return

        if chat_buf:
            _send_prompt(prompt, chat_buf)
    except Exception as e:
        util.log_info(f"Error submitting prompt: {e}")


def send_agent_approval(
    approved, req_id, error=None, feedback=None, result=None, allow_commit_retry=None
):
    params = {"approved": bool(approved)}
    if error is not None:
        params["error"] = str(error)
    if feedback is not None:
        params["feedback"] = str(feedback)
    if result is not None:
        params["result"] = result
    if allow_commit_retry is not None:
        params["allow_commit_retry"] = bool(allow_commit_retry)
    req = {"jsonrpc": "2.0", "id": str(req_id), "method": "chat", "params": params}
    util.send_channel_request(req, True)


def send_chat_termination(req_id):
    req = {
        "jsonrpc": "2.0",
        "id": str(req_id),
        "method": "chat",
        "params": {"terminate": True},
    }
    util.send_channel_request(req, True)


def _on_chat_buffer_closed(buf_num):
    try:
        buffer = _get_buffer(buf_num)
        req_id = ""
        prompt_buf_num = None
        if buffer is not None:
            _set_waiting(buffer, False)
            req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
            prompt_buf_num = buffer.vars.get("vimini_prompt_buf_num")

        prompt_buffers = []
        if prompt_buf_num:
            prompt_buffers.append(prompt_buf_num)

        for b in vim.buffers:
            try:
                if b.name and os.path.basename(b.name) == "Prompt":
                    p_req = _to_str(b.vars.get("vimini_prompt_req_id", ""))
                    if not req_id or p_req == req_id:
                        prompt_buffers.append(b.number)
            except Exception:
                pass

        for p_num in set(prompt_buffers):
            try:
                vim.command(f"bwipeout! {p_num}")
            except Exception:
                pass

        if req_id:
            h = get_handler(req_id)
            if isinstance(h, ChatChannelHandler):
                h._revert_pending_commit()
                h.clear_pending_request(buffer=buffer)
            unregister_handler(req_id)
            send_chat_termination(req_id)
        util.display_message("Chat session has been terminated.", history=True)
    except Exception as e:
        util.log_info(f"Error in _on_chat_buffer_closed: {e}")


def _open_denial_prompt_window(req_id, denial_type="patch"):
    try:
        chat_buf = _find_chat_buffer(req_id)
        if not chat_buf:
            if denial_type == "commit":
                send_agent_approval(False, req_id, allow_commit_retry=False)
            else:
                send_agent_approval(False, req_id)
            return

        for b in vim.buffers:
            if b.name and os.path.basename(b.name) == "Prompt":
                try:
                    vim.command(f"bwipeout! {b.number}")
                except Exception:
                    pass

        chat_win = None
        for w in vim.windows:
            if w.buffer.number == chat_buf.number:
                chat_win = w
                break

        if chat_win is not None:
            vim.current.window = chat_win

        vim.command("belowright 5new")
        prompt_buf = vim.current.buffer
        prompt_buf_num = prompt_buf.number

        vim.command("silent! file Prompt")
        prompt_buf.options["buftype"] = "nofile"
        prompt_buf.options["bufhidden"] = "wipe"
        prompt_buf.options["swapfile"] = False
        prompt_buf.options["modifiable"] = True

        prompt_buf.vars["vimini_prompt_req_id"] = req_id
        prompt_buf.vars["vimini_is_denial_prompt"] = 1
        prompt_buf.vars["vimini_denial_type"] = denial_type
        prompt_buf.vars["vimini_denial_handled"] = 0
        title.update_title(prompt_buf)

        chat_buf.vars["vimini_prompt_buf_num"] = prompt_buf_num

        prefix = COMMIT_DENIAL_PREFIX if denial_type == "commit" else DENIAL_PREFIX
        prompt_buf[:] = [HINT_MSG, prefix]

        util.setup_highlights()
        vim.command("syntax match ViminiPromptHint '^Press .* to submit prompt$'")

        # Buffer-local mappings to submit prompt
        vim.command(
            f"nnoremap <buffer><silent> <CR> :py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"inoremap <buffer><silent> <C-s> <Esc>:py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"nnoremap <buffer><silent> <C-s> :py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"inoremap <buffer><silent> <C-x><CR> <Esc>:py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"inoremap <buffer><silent> <C-CR> <Esc>:py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )
        vim.command(
            f"nnoremap <buffer><silent> <C-CR> :py3 from vimini.chat import submit_prompt; submit_prompt({prompt_buf_num})<CR>"
        )

        # Autocmd to handle closing prompt buffer without submitting
        vim.command(
            f"autocmd BufUnload <buffer> py3 from vimini.chat import _on_denial_prompt_closed; _on_denial_prompt_closed({prompt_buf_num}, '{req_id}')"
        )
        vim.command("autocmd BufEnter <buffer> startinsert!")

        vim.current.window.cursor = (2, len(prefix))
        vim.command("startinsert!")
        if denial_type == "commit":
            util.display_message(
                "Enter feedback for refusing the commit, or submit empty/close to cancel without feedback.",
                history=True,
            )
        else:
            util.display_message(
                "Enter feedback for denying the patch, or submit empty/close to cancel without feedback.",
                history=True,
            )
    except Exception as e:
        util.log_info(f"Error opening denial prompt window: {e}")
        if denial_type == "commit":
            send_agent_approval(False, req_id, allow_commit_retry=False)
        else:
            send_agent_approval(False, req_id)


def _open_commit_denial_prompt_window(req_id):
    _open_denial_prompt_window(req_id, denial_type="commit")


def handle_chat_commit_accepted(
    req_id, summary="", committed_files=None, excluded_files=None, commit_message=""
):
    chat_buf = _find_chat_buffer(req_id)
    if chat_buf:
        lines = [f"[Commit successful: {summary}]"]
        if excluded_files:
            lines.append(f"[Excluded files left unstaged: {', '.join(excluded_files)}]")
        _append_block_to_buffer(chat_buf, lines, trailing_blank=True)
    send_agent_approval(
        True,
        req_id,
        result={
            "summary": summary,
            "committed_files": list(committed_files or []),
            "excluded_files": list(excluded_files or []),
            "commit_message": commit_message,
        },
    )


def handle_chat_commit_error(req_id, error_message):
    chat_buf = _find_chat_buffer(req_id)
    if chat_buf:
        _append_block_to_buffer(
            chat_buf, [f"[Commit failed: {error_message}]"], trailing_blank=True
        )
    send_agent_approval(False, req_id, error=error_message)


def _on_denial_prompt_closed(prompt_buf_num, req_id):
    try:
        buf = _get_buffer(int(prompt_buf_num))
        handled = 0
        denial_type = "patch"
        if buf is not None:
            handled = int(buf.vars.get("vimini_denial_handled", 0))
            denial_type = (
                _to_str(buf.vars.get("vimini_denial_type", "patch")) or "patch"
            )
        if handled:
            return
        if buf is not None:
            buf.vars["vimini_denial_handled"] = 1
        if denial_type == "commit":
            chat_buf = _find_chat_buffer(str(req_id))
            if chat_buf:
                _append_block_to_buffer(
                    chat_buf,
                    ["[Commit cancelled by user]"],
                    trailing_blank=True,
                )
            util.display_message(
                "Commit refused without feedback. Canceling operation...", history=True
            )
            send_agent_approval(False, str(req_id), allow_commit_retry=False)
        else:
            util.display_message(
                "Patch denied without feedback. Canceling operation...", history=True
            )
            send_agent_approval(False, str(req_id))
    except Exception as e:
        util.log_info(f"Error in _on_denial_prompt_closed: {e}")


def _on_patch_buffer_closed(req_id):
    try:
        req_id = str(req_id)
        handled = int(vim.eval("get(b:, 'vimini_patch_handled', 0)"))
        if handled:
            return
        vim.command("let b:vimini_patch_handled = 1")
        vim.command(
            f"call timer_start(0, {{-> execute('py3 from vimini.chat import _open_denial_prompt_window; _open_denial_prompt_window(\"{req_id}\")')}})"
        )
    except Exception as e:
        util.log_info(f"Error in _on_patch_buffer_closed: {e}")


def _open_patch_buffer(temp_file, req_id, project_root=None):
    if not temp_file or not os.path.exists(temp_file):
        util.display_message("Error: Patch temp file does not exist.", error=True)
        send_agent_approval(
            False,
            req_id,
            error="Patch temp file does not exist. Please send the entire file contents using file_path and file_content, or verify that the patch is properly formatted and retry.",
        )
        return

    diff_content = ""
    try:
        with open(temp_file, "r", encoding="utf-8") as f:
            diff_content = f.read()
    except Exception as e:
        util.log_info(f"Error reading patch temp file: {e}")
        util.display_message(f"Error reading patch temp file: {e}", error=True)
        send_agent_approval(
            False,
            req_id,
            error=f"Error reading patch temp file: {e}. Please send the entire file contents using file_path and file_content, or verify that the patch is properly formatted and retry.",
        )
        return

    if not diff_content.strip():
        util.display_message("Error: Patch content is empty.", error=True)
        send_agent_approval(
            False,
            req_id,
            error="Patch content is empty. Please send the entire file contents using file_path and file_content, or verify that the patch is properly formatted and retry.",
        )
        return

    try:
        if not project_root:
            project_root = util.get_git_repo_root()
            if not project_root:
                util.display_message(
                    "Error: Patches can only be applied to git repositories.",
                    error=True,
                )
                project_root = os.getcwd()

        fixed_lines = []
        raw_chunks = []
        current_chunk = []
        for line in diff_content.strip("\n").split("\n"):
            if line.startswith("diff --git ") or line.startswith("--- "):
                if current_chunk and any(
                    l.startswith("@@ ") or l.startswith("+++ ") for l in current_chunk
                ):
                    raw_chunks.append(current_chunk)
                    current_chunk = []
            current_chunk.append(line)
        if current_chunk:
            raw_chunks.append(current_chunk)

        for chunk in raw_chunks:
            rel_path = None
            for l in chunk:
                if l.startswith("--- "):
                    p = l[4:].strip().split("\t")[0]
                    if p != "/dev/null":
                        if p.startswith("a/"):
                            p = p[2:]
                        rel_path = p
                        break
                elif l.startswith("+++ "):
                    p = l[4:].strip().split("\t")[0]
                    if p != "/dev/null":
                        if p.startswith("b/"):
                            p = p[2:]
                        rel_path = p
                        break
                elif l.startswith("diff --git "):
                    parts = l.split()
                    if len(parts) >= 4:
                        p = parts[3]
                        if p.startswith("b/"):
                            p = p[2:]
                        elif p.startswith("a/"):
                            p = p[2:]
                        rel_path = p
                        break

            abs_path = os.path.join(project_root, rel_path) if rel_path else None
            file_exists = os.path.exists(abs_path) if abs_path else True
            chunk_str = "\n".join(chunk)
            processed = _process_x_diff_chunks(chunk_str, rel_path or "", file_exists)
            if processed:
                fixed_lines.extend(processed)
            else:
                fixed_lines.extend(chunk)

        if fixed_lines:
            diff_content = "\n".join(fixed_lines) + "\n"
    except Exception as e:
        util.log_info(f"Error processing patch temp file: {e}")
    if not project_root:
        project_root = util.get_git_repo_root() or os.getcwd()

    try:
        util.new_split()
        base_buffer_name = f"[{req_id}] Vimini Code"
        safe_name = base_buffer_name.replace(" ", "\\ ")
        vim.command(f"file {safe_name}")
        buffer = vim.current.buffer
        buffer.options["buftype"] = "nofile"
        buffer.options["bufhidden"] = "wipe"
        buffer.options["swapfile"] = 0

        buffer.vars["vimini_project_root"] = project_root
        buffer.vars["vimini_chat_job_id"] = req_id
        buffer.vars["vimini_is_chat_patch"] = 1
        buffer.vars["vimini_patch_handled"] = 0

        summary_lines = [
            f"# Request Summary (Chat Patch - Req Id {req_id})",
            "",
            "## Agent Patch Request",
            "The agent requested code modifications below.",
            "Run :ViminiApply to apply these changes, or close this buffer (:q) to reject with feedback.",
            "",
            "---",
            "",
            _DIFF_SEPARATOR,
        ]
        if not diff_content.endswith("\n"):
            diff_content += "\n"

        buffer[:] = summary_lines + diff_content.splitlines()

        vim.command("setlocal filetype=diff")
        vim.command(
            f"autocmd BufUnload <buffer> py3 from vimini.chat import _on_patch_buffer_closed; _on_patch_buffer_closed('{req_id}')"
        )

        util.display_message(
            "Patch buffer opened. Run :ViminiApply to apply changes.", history=True
        )
        vim.command("redraw!")
        notify_chat_user(get_chat_notification_mode(project_root))
        title.set_buffer_notification(buffer.number)
    except Exception as e:
        util.log_info(f"Error creating patch buffer: {e}")
        send_agent_approval(
            False,
            req_id,
            error=f"Error creating patch buffer: {e}. Please verify that the patch is properly formatted and retry.",
        )


def _get_project_override_or_global(
    key, valid_choices, global_getter, project_root=None
):
    """
    Resolves a per-project choice option that may be 'Global Default' or one of
    `valid_choices`. Explicit valid overrides beat the global setting; 'Global
    Default', unset, or invalid values fall back to `global_getter()`. Invalid
    values are logged once via `util.log_info`.
    """
    proj_val = get_project_config(key, start_dir=project_root, default="Global Default")
    if proj_val is None:
        return global_getter()
    if isinstance(proj_val, str):
        norm = proj_val.strip().lower()
        if norm == "global default":
            return global_getter()
        for choice in valid_choices:
            if norm == choice.lower():
                return choice
    warn_key = (project_root or "", key, repr(proj_val))
    if warn_key not in _LOGGED_INVALID_PROJECT_OVERRIDES:
        _LOGGED_INVALID_PROJECT_OVERRIDES.add(warn_key)
        allowed = ", ".join(("Global Default", *valid_choices))
        util.log_info(
            f"Invalid per-project '{key}' value {proj_val!r} "
            f"(expected one of: {allowed}); falling back to global default."
        )
    return global_getter()


def get_chat_interaction_mode(project_root=None):
    """
    Returns the effective chat interaction mode ('Pop-up' or 'inline') for
    ViminiChat. Per-project 'chat-interaction' overrides the global setting
    only when explicitly set to 'Pop-up' or 'inline' (not 'Global Default').
    """
    return _get_project_override_or_global(
        "chat-interaction",
        CHAT_INTERACTION_CHOICES,
        get_global_chat_interaction,
        project_root=project_root,
    )


def get_chat_notification_mode(project_root=None):
    """
    Returns the effective chat notification mode ('Off', 'Terminal Bell', or
    'aplay') for ViminiChat. Per-project 'chat-notification' overrides the
    global setting only when explicitly set to 'Off', 'Terminal Bell', or
    'aplay' (not 'Global Default').
    """
    return _get_project_override_or_global(
        "chat-notification",
        CHAT_NOTIFICATION_CHOICES,
        get_global_chat_notification,
        project_root=project_root,
    )


def _expand_inline_keys(valid_keys):
    expanded = []
    seen = set()
    for key in valid_keys:
        key_str = str(key)
        candidates = (
            [key_str.lower(), key_str.upper()]
            if len(key_str) == 1 and key_str.isalpha()
            else [key_str]
        )
        for c in candidates:
            if c and c not in seen:
                seen.add(c)
                expanded.append(c)
    return expanded


def _exec_in_buffer(buf_num, vim_cmds):
    """
    Executes Vim commands in the context of `buf_num` without stealing focus
    or disturbing Insert mode in another buffer.
    Returns True if executed immediately, False if buffer is not visible.
    """
    if not vim_cmds:
        return True
    try:
        if getattr(vim.current.buffer, "number", None) == int(buf_num):
            for cmd in vim_cmds:
                vim.command(cmd)
            return True
    except Exception:
        pass
    try:
        win_ids = vim.eval(f"win_findbuf({int(buf_num)})")
        win_id = int(win_ids[0]) if win_ids else -1
        if win_id <= 0:
            win_id = int(vim.eval(f"bufwinid({int(buf_num)})"))
    except Exception:
        win_id = -1
    if win_id > 0:
        for cmd in vim_cmds:
            escaped = cmd.replace("'", "''")
            vim.command(f"call win_execute({win_id}, '{escaped}')")
        return True
    return False


def _install_inline_key_mappings(buf_num, valid_keys):
    mapped_keys = _expand_inline_keys(valid_keys)
    cmds = [
        f"nnoremap <buffer><silent> {k} :py3 from vimini.chat import _handle_inline_response; _handle_inline_response({int(buf_num)}, '{k}')<CR>"
        for k in mapped_keys
    ]
    if not _exec_in_buffer(buf_num, cmds):
        try:
            vim.command(
                f"autocmd BufEnter,BufWinEnter <buffer={int(buf_num)}> ++once py3 from vimini.chat import _sync_inline_mappings; _sync_inline_mappings({int(buf_num)})"
            )
        except Exception as e:
            util.log_info(f"Error scheduling inline key mappings: {e}")
    return mapped_keys


def _remove_inline_key_mappings(buf_num, mapped_keys):
    if not mapped_keys:
        return
    cmds = [f"silent! nunmap <buffer> {k}" for k in mapped_keys]
    _exec_in_buffer(buf_num, cmds)


def _sync_inline_mappings(buf_num):
    try:
        buffer = _get_buffer(int(buf_num))
        if buffer is None:
            return
        req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
        handler = get_handler(req_id) if req_id else None
        if isinstance(handler, ChatChannelHandler) and handler.pending_request:
            _install_inline_key_mappings(
                buffer.number, handler.pending_request["valid_keys"].keys()
            )
    except Exception as e:
        util.log_info(f"Error syncing inline key mappings: {e}")


def _handle_inline_response(buf_num, key):
    try:
        buffer = _get_buffer(int(buf_num))
        if buffer is None:
            return
        req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
        handler = get_handler(req_id) if req_id else None
        if not isinstance(handler, ChatChannelHandler) or not handler.pending_request:
            _remove_inline_key_mappings(buffer.number, [key])
            return
        norm_key = str(key).lower()
        pending = handler.pending_request
        if norm_key not in pending["valid_keys"]:
            return
        handler.pending_request = None
        _remove_inline_key_mappings(buffer.number, pending.get("mapped_keys", []))
        _set_waiting(buffer, True)
        title.clear_dialog_notification(pending.get("notify_key"))
        value = pending["valid_keys"][norm_key]
        on_answer = pending.get("on_answer")
        if callable(on_answer):
            on_answer(norm_key, value)
    except Exception as e:
        util.log_info(f"Error handling inline response: {e}")


def _request_tool_permission(req_id, tool, cmd=None, project_root=None):
    if tool == "build_code":
        tool_label = "Build"
    elif tool == "fix_format":
        tool_label = "Format"
    elif tool == "propose_commit":
        tool_label = "Commit"
    elif tool == "fetch_url":
        tool_label = "Web Fetch"
    else:
        tool_label = "Test"

    if tool == "propose_commit":
        # The subject comes from the model: flatten it so it cannot inject
        # extra popup lines, and cap its length like the commit buffer does.
        cmd = sanitize_single_line(cmd, max_length=MAX_COMMIT_SUBJECT_LENGTH)
        popup_content = ["Propose Git Commit?", ""]
        if cmd:
            popup_content.append(f"Subject: {cmd}")
        popup_content.extend(
            [
                "",
                "---",
                "Allow agent to format, stage changes, and open commit buffer? [y/n]",
            ]
        )
    elif tool == "fetch_url":
        cmd = sanitize_single_line(cmd, max_length=MAX_DISPLAY_LINE_LENGTH)
        popup_content = ["Fetch Web URL?", ""]
        if cmd:
            popup_content.append(f"Request: {cmd}")
        else:
            popup_content.append("Tool: fetch_url")
        popup_content.extend(["", "---", "Allow web request? [y/n]"])
    else:
        # Commands come from the model as well; flatten them to one line before
        # embedding them in the popup.
        cmd = sanitize_single_line(cmd, max_length=MAX_DISPLAY_LINE_LENGTH)
        popup_content = [f"Execute {tool_label} Command?", ""]
        if cmd:
            popup_content.append(f"Command: {cmd}")
        else:
            popup_content.append(f"Tool: {tool}")
        popup_content.extend(["", "---", "Allow execution? [y/n]"])

    notify_chat_user(get_chat_notification_mode(project_root))
    notify_key = ("popup", str(req_id), object())
    title.set_dialog_notification(notify_key)

    confirmed = False
    try:
        try:
            answer = util.prompt_popup_choice(
                popup_content,
                title=f" Confirm {tool_label} Execution ",
                valid_keys=("y", "n"),
            )
            confirmed = answer == "y"
        except Exception as e:
            util.log_info(f"Popup creation failed, falling back to confirm: {e}")
            try:
                prompt_msg = (
                    f"Allow agent to execute {tool_label} command ({cmd or tool})?"
                )
                safe_prompt_msg = prompt_msg.replace("'", "''")
                res = vim.eval(f"confirm('{safe_prompt_msg}', \"&Yes\\n&No\", 2)")
                confirmed = int(res) == 1
            except Exception as e2:
                util.log_info(f"Fallback confirm failed: {e2}")
                confirmed = False
    finally:
        title.clear_dialog_notification(notify_key)

    return confirmed


class ChatChannelHandler(StreamBufferHandler):
    """
    Handles channel responses from the agent server for interactive chat sessions.
    Chat sessions are multi-turn and persist until explicitly terminated or closed.
    """

    def __init__(self, req_id, buffer=None):
        super().__init__(req_id, buffer=buffer, name_hint="Vimini Chat")
        self.pending_request = None
        self.reset_turn_state()
        self.pending_commit_ctx = None
        self.last_commit_options = None

    def _revert_pending_commit(self):
        if self.pending_commit_ctx is not None:
            commit.revert_commit_prep(self.pending_commit_ctx)
            self.pending_commit_ctx = None
        self.last_commit_options = None

    def reset_turn_state(self):
        super().reset_turn_state()
        self.in_response = False

    def clear_pending_request(self, buffer=None):
        pending = self.pending_request
        self.pending_request = None
        if pending:
            title.clear_dialog_notification(pending.get("notify_key"))
            buf = buffer if buffer is not None else self.get_buffer()
            if buf is not None:
                _remove_inline_key_mappings(buf.number, pending.get("mapped_keys", []))

    def _write_inline_status(self, buffer, status_line):
        self.reset_turn_state()
        _append_block_to_buffer(buffer, [status_line], trailing_blank=True)

    def start_inline_request(
        self, buffer, prompt_text, valid_keys, on_answer, project_root=None
    ):
        """
        Displays an inline request in the chat buffer prefixed with
        AGENT_REQUEST_PREFIX (highlighted red) and installs buffer-local
        normal-mode key mappings strictly for `valid_keys`.
        """
        self.clear_pending_request(buffer=buffer)
        self.reset_turn_state()
        normalized_keys = {str(k).lower(): v for k, v in valid_keys.items()}
        lines = [
            f"{AGENT_REQUEST_PREFIX}{line}" for line in str(prompt_text).split("\n")
        ]
        _append_block_to_buffer(buffer, lines)
        _set_action_required(buffer)
        mapped_keys = _install_inline_key_mappings(
            buffer.number, normalized_keys.keys()
        )
        notify_key = ("inline", str(self.req_id), object())
        self.pending_request = {
            "valid_keys": normalized_keys,
            "mapped_keys": mapped_keys,
            "on_answer": on_answer,
            "notify_key": notify_key,
        }
        if project_root is None:
            project_root = _get_project_root(buffer)
        notify_chat_user(get_chat_notification_mode(project_root))
        title.set_dialog_notification(notify_key)

    def _has_pending_a_prefix(self, buffer):
        if not buffer:
            return False
        last = str(buffer[-1])
        if last.startswith(T_prefix):
            return False
        if last == _get_a_prefix() or last == A_prefix:
            return True
        if len(buffer) >= 2 and buffer[-2] == "---" and last.endswith(A_prefix):
            model_part = last[: -len(A_prefix)]
            return bool(model_part) and all(
                c.isalnum() or c in "-._ " for c in model_part
            )
        return False

    def _clear_pending_a_prefix(self, buffer):
        if self._has_pending_a_prefix(buffer):
            try:
                was_modifiable = bool(buffer.options["modifiable"])
            except Exception:
                was_modifiable = True
            try:
                buffer.options["modifiable"] = 1
                if len(buffer) == 1:
                    buffer[:] = []
                else:
                    del buffer[-1]
            except Exception:
                pass
            finally:
                if not was_modifiable:
                    try:
                        buffer.options["modifiable"] = 0
                    except Exception:
                        pass

    def _write_response_chunk(self, buffer, text):
        if not text:
            return
        if not self.in_response:
            clean_text = text.lstrip("\n")
            if not clean_text:
                return
            if self._has_pending_a_prefix(buffer):
                _write_to_buffer(buffer, clean_text, append_to_last=True)
            else:
                prefixed_text = f"{_get_a_prefix()}{clean_text}"
                if len(buffer) > 0 and not (len(buffer) == 1 and buffer[0] == ""):
                    prefixed_text = "\n" + prefixed_text
                _write_to_buffer(buffer, prefixed_text, append_to_last=True)
            self.in_response = True
        else:
            _write_to_buffer(buffer, text, append_to_last=True)

    def _open_commit_buffer_for_ctx(self, subject, body, commit_ctx, project_root=None):
        try:
            tmp_file = commit.open_commit_buffer(
                subject=subject,
                body=body,
                repo_path=commit_ctx.get("repo_path", ""),
                diff_stat_output=commit_ctx.get("diff_stat_output", ""),
                commit_files=commit_ctx.get("commit_files", []),
                regenerate=bool(commit_ctx.get("regenerate", False)),
                amend=bool(commit_ctx.get("amend", False)),
                orig_head=commit_ctx.get("orig_head", ""),
                assistant=bool(commit_ctx.get("assistant", True)),
                chat_req_id=self.req_id,
            )
            if not tmp_file:
                # open_commit_buffer() already reported this failure to the
                # agent (see commit._notify_chat_commit_error), so clear the
                # waiting state ourselves instead of hoping for a follow-up
                # "error"/"done" response that may never arrive.
                _set_waiting(self.get_buffer(), False)
                return
            notify_root = (
                project_root
                or commit_ctx.get("repo_path")
                or _get_project_root(self.get_buffer())
            )
            notify_chat_user(get_chat_notification_mode(notify_root))
            commit_buf_num = None
            try:
                for b in vim.buffers:
                    try:
                        if (
                            _to_str(b.vars.get("vimini_commit_tmp_file", ""))
                            == tmp_file
                        ):
                            commit_buf_num = b.number
                            break
                    except Exception:
                        pass
                if commit_buf_num is None and vim.current.buffer is not None:
                    commit_buf_num = vim.current.buffer.number
            except Exception:
                commit_buf_num = None
            title.set_buffer_notification(commit_buf_num)
        except Exception as e:
            commit.revert_commit_prep(commit_ctx)
            util.display_message(f"Error opening commit buffer: {e}", error=True)
            send_agent_approval(
                False, self.req_id, error=f"Error opening commit buffer: {e}"
            )
            # The rejection above is the only answer the agent gets for this
            # request. Do not rely on a follow-up "error"/"done" response to
            # clear the waiting state, otherwise the chat buffer stays stuck
            # in "[Processing...]" and the user cannot prompt again.
            _set_waiting(self.get_buffer(), False)

    def _prepare_and_open_commit(
        self, subject, body, repo_path, amend, regenerate, assistant, run_format
    ):
        prep_kwargs = {"amend": amend, "regenerate": regenerate}
        if not run_format:
            prep_kwargs["run_format"] = False
        commit_ctx, err_msg = commit.prepare_commit(repo_path, **prep_kwargs)
        if not commit_ctx:
            send_agent_approval(
                False, self.req_id, error=err_msg or "No changes to commit."
            )
            # Nothing else will be sent for this request: unblock the chat
            # instead of leaving it in "[Processing...]" until (and unless)
            # the agent reacts with an "error"/"done" response.
            _set_waiting(self.get_buffer(), False)
            return
        commit_ctx["assistant"] = assistant
        self._open_commit_buffer_for_ctx(subject, body, commit_ctx)

    def _handle_propose_commit(self, result, buffer):
        # Defense in depth: the subject is written into the commit buffer and
        # into popup content, so re-sanitize it even though the agent already
        # validated it.
        subject, subject_err = sanitize_commit_subject(result.get("subject", ""))
        body = result.get("body", "")
        amend_arg = bool(result.get("amend", False))
        user_initiated = bool(result.get("user_initiated", False))

        if subject_err:
            util.log_info(f"Rejected unsafe commit subject: {subject_err}")
            # Do not leave a prepared (staged) commit dangling when refusing.
            self._revert_pending_commit()
            send_agent_approval(False, self.req_id, error=subject_err)
            return

        if self.pending_commit_ctx is not None:
            commit_ctx = self.pending_commit_ctx
            self.pending_commit_ctx = None
            self._open_commit_buffer_for_ctx(subject, body, commit_ctx)
            return

        repo_path = _get_repo_path(buffer)
        project_root = repo_path or os.getcwd()
        perm = _commit_permission(project_root)
        perm_val = perm.strip().lower() if isinstance(perm, str) else "user-only"
        if perm_val == "deny":
            send_agent_approval(
                False,
                self.req_id,
                error="Commit denied by project configuration (commit-permission = Deny).",
            )
            return

        def _continue_after_commit_approval():
            if not repo_path:
                send_agent_approval(
                    False, self.req_id, error="Not inside a git repository."
                )
                return

            if user_initiated and self.last_commit_options:
                amend = bool(self.last_commit_options.get("amend", False))
                regenerate = bool(self.last_commit_options.get("regenerate", False))
                assistant = bool(self.last_commit_options.get("assistant", True))
            else:
                amend = amend_arg
                regenerate = False
                assistant = True

            run_format = True
            if not user_initiated and perm_val == "allow" and not regenerate:
                format_config = get_project_tool_config(
                    "format", start_dir=project_root
                )
                if format_config:
                    format_perm = get_project_config(
                        "format-permission", start_dir=project_root, default="Allow"
                    )
                    format_perm_val = (
                        format_perm.strip().lower()
                        if isinstance(format_perm, str)
                        else "ask"
                    )
                    if format_perm_val == "deny":
                        run_format = False
                    elif format_perm_val != "allow":
                        is_valid, cmd_or_err = validate_tool_call(
                            "format", {}, format_config
                        )
                        if is_valid:
                            if get_chat_interaction_mode(project_root) == "inline":
                                safe_cmd = sanitize_single_line(
                                    cmd_or_err, max_length=MAX_DISPLAY_LINE_LENGTH
                                )
                                prompt_text = (
                                    f"Execute Format command ({safe_cmd})? "
                                    "Allow execution? [y/n]"
                                )

                                def _on_format_answer(_key, is_approved):
                                    status_line = (
                                        "Allowed (Format)."
                                        if is_approved
                                        else "Denied (Format)."
                                    )
                                    self._write_inline_status(buffer, status_line)
                                    self._prepare_and_open_commit(
                                        subject,
                                        body,
                                        repo_path,
                                        amend,
                                        regenerate,
                                        assistant,
                                        run_format=is_approved,
                                    )

                                self.start_inline_request(
                                    buffer,
                                    prompt_text,
                                    {"y": True, "n": False},
                                    _on_format_answer,
                                    project_root=project_root,
                                )
                                return
                            if not _request_tool_permission(
                                self.req_id,
                                "fix_format",
                                cmd_or_err,
                                project_root=project_root,
                            ):
                                run_format = False

            self._prepare_and_open_commit(
                subject,
                body,
                repo_path,
                amend,
                regenerate,
                assistant,
                run_format=run_format,
            )

        if not user_initiated:
            if perm_val not in ("ask", "allow"):
                send_agent_approval(
                    False,
                    self.req_id,
                    error="Commit denied: project commit-permission is User-Only.",
                )
                return
            if perm_val == "ask":
                if get_chat_interaction_mode(project_root) == "inline":
                    prompt_text = (
                        f"Propose Git Commit (Subject: {subject})? "
                        "Allow agent to format, stage changes, and open commit buffer? [y/n]"
                    )

                    def _on_commit_answer(_key, is_approved):
                        status_line = (
                            "Allowed (Opening commit buffer)."
                            if is_approved
                            else "Denied (Commit)."
                        )
                        self._write_inline_status(buffer, status_line)
                        if is_approved:
                            _continue_after_commit_approval()
                        else:
                            send_agent_approval(
                                False,
                                self.req_id,
                                error="Commit request was refused by the user.",
                            )

                    self.start_inline_request(
                        buffer,
                        prompt_text,
                        {"y": True, "n": False},
                        _on_commit_answer,
                        project_root=project_root,
                    )
                    return
                if not _request_tool_permission(
                    self.req_id, "propose_commit", subject, project_root=project_root
                ):
                    send_agent_approval(
                        False,
                        self.req_id,
                        error="Commit request was refused by the user.",
                    )
                    return

        _continue_after_commit_approval()

    def handle_response(self, result):
        if not isinstance(result, dict):
            return

        status = result.get("status")
        buffer = self.get_buffer()

        if buffer is None:
            return

        if status == "thought":
            thought_text = result.get("thought", "")
            verbose = result.get("verbose")
            if verbose is None:
                try:
                    verbose = vim.eval("get(g:, 'vimini_thinking', 'on')") == "on"
                except Exception:
                    verbose = True
            if verbose and thought_text:
                self.in_response = False
                if not self.in_thought:
                    self._clear_pending_a_prefix(buffer)
                self.handle_thought(thought_text, verbose=True)

        elif status == "chunk":
            text = result.get("text", "")
            if text:
                self.in_thought = False
                self.thought_at_line_start = True
                if result.get("tool_output"):
                    self.reset_turn_state()
                    self._clear_pending_a_prefix(buffer)
                    _write_to_buffer(buffer, text, append_to_last=True)
                else:
                    self._write_response_chunk(buffer, text)

        elif status == "tool_use_requested":
            self.reset_turn_state()
            self._clear_pending_a_prefix(buffer)
            tool = result.get("tool", "")
            temp_file = result.get("temp_file")

            if tool == "apply_patch":
                file_path = sanitize_single_line(
                    result.get("file_path"), max_length=MAX_DISPLAY_LINE_LENGTH
                )
                target_str = f" for {file_path}" if file_path else f"({temp_file})"
                req_line = f"\nAgent Requested: apply_patch{target_str}"
            elif tool in ("build_code", "test_code", "fix_format"):
                # Commands are model-influenced; keep them on one line.
                cmd = sanitize_single_line(
                    result.get("command"), max_length=MAX_DISPLAY_LINE_LENGTH
                )
                cmd_str = f": {cmd}" if cmd else ""
                req_line = f"\nAgent Requested: {tool}{cmd_str}"
            elif tool == "propose_commit":
                # Re-sanitize on the client side as well: the subject is
                # interpolated into a buffer line and must never add lines.
                subject, _subject_err = sanitize_commit_subject(
                    result.get("subject", "")
                )
                req_line = f'\nAgent Requested: propose_commit("{subject}")'
            elif tool == "fetch_url":
                safe_method = sanitize_single_line(
                    result.get("method") or "GET", max_length=16
                )
                safe_url = sanitize_single_line(
                    result.get("url") or "", max_length=MAX_DISPLAY_LINE_LENGTH
                )
                req_line = f"\nAgent Requested: fetch_url({safe_method} {safe_url})"
            else:
                args = result.get("args", {})
                if isinstance(args, dict):
                    args_str = ", ".join(f"{k}={repr(v)}" for k, v in args.items())
                else:
                    args_str = str(args) if args else ""
                req_line = f"\nAgent Requested: {tool}({args_str})"

            _write_to_buffer(buffer, req_line, append_to_last=True)

            if tool in (
                "list_directory",
                "read_file",
                "list_git_commits",
                "get_git_commit",
                "git_grep",
                "git_diff",
            ):
                send_agent_approval(True, self.req_id)
            elif tool == "apply_patch":
                project_root = _get_project_root(buffer)
                _open_patch_buffer(temp_file, self.req_id, project_root=project_root)
            elif tool == "propose_commit":
                self._handle_propose_commit(result, buffer)
            elif tool == "fetch_url":
                project_root = _get_project_root(buffer)
                perm_val = get_web_fetch_permission(start_dir=project_root)
                if perm_val == "allow":
                    send_agent_approval(True, self.req_id)
                elif perm_val == "disabled":
                    send_agent_approval(False, self.req_id)
                else:
                    safe_method = sanitize_single_line(
                        result.get("method") or "GET", max_length=16
                    )
                    safe_url = sanitize_single_line(
                        result.get("url") or "", max_length=MAX_DISPLAY_LINE_LENGTH
                    )
                    target_desc = f"{safe_method} {safe_url}".strip()
                    interaction_mode = get_chat_interaction_mode(project_root)
                    if interaction_mode == "inline":
                        prompt_text = (
                            f"Fetch URL ({target_desc})? Allow web request? [y/n]"
                        )

                        def _on_web_answer(_key, is_approved):
                            status_line = (
                                "Allowed (Web Fetch)."
                                if is_approved
                                else "Denied (Web Fetch)."
                            )
                            self._write_inline_status(buffer, status_line)
                            send_agent_approval(is_approved, self.req_id)

                        self.start_inline_request(
                            buffer,
                            prompt_text,
                            {"y": True, "n": False},
                            _on_web_answer,
                            project_root=project_root,
                        )
                    else:
                        approved = _request_tool_permission(
                            self.req_id, tool, target_desc, project_root=project_root
                        )
                        send_agent_approval(approved, self.req_id)
            elif tool in ("build_code", "test_code", "fix_format"):
                if tool == "build_code":
                    tool_label = "build"
                elif tool == "fix_format":
                    tool_label = "format"
                else:
                    tool_label = "test"
                cmd = result.get("command")
                project_root = _get_project_root(buffer)
                perm = get_project_config(
                    f"{tool_label}-permission",
                    start_dir=project_root,
                    default="Allow" if tool_label == "format" else "Ask",
                )
                perm_val = perm.strip().lower() if isinstance(perm, str) else "ask"

                if perm_val == "allow":
                    approved = True
                    send_agent_approval(approved, self.req_id)
                elif perm_val == "deny":
                    approved = False
                    send_agent_approval(approved, self.req_id)
                else:
                    interaction_mode = get_chat_interaction_mode(project_root)
                    if interaction_mode == "inline":
                        display_label = tool_label.capitalize()
                        target_desc = (
                            sanitize_single_line(
                                cmd, max_length=MAX_DISPLAY_LINE_LENGTH
                            )
                            if cmd
                            else tool
                        )
                        prompt_text = f"Execute {display_label} command ({target_desc})? Allow execution? [y/n]"

                        def _on_answer(_key, is_approved):
                            status_line = (
                                f"Allowed ({display_label})."
                                if is_approved
                                else f"Denied ({display_label})."
                            )
                            self._write_inline_status(buffer, status_line)
                            send_agent_approval(is_approved, self.req_id)

                        self.start_inline_request(
                            buffer,
                            prompt_text,
                            {"y": True, "n": False},
                            _on_answer,
                            project_root=project_root,
                        )
                    else:
                        approved = _request_tool_permission(
                            self.req_id, tool, cmd, project_root=project_root
                        )
                        send_agent_approval(approved, self.req_id)
            else:
                send_agent_approval(False, self.req_id)

        elif status in ("done", "ok"):
            self._revert_pending_commit()
            _set_waiting(buffer, False)
            text = result.get("text", "")
            if text:
                self.in_thought = False
                self.thought_at_line_start = True
                self._write_response_chunk(buffer, text)
            self.reset_turn_state()
            _append_block_to_buffer(buffer, [WAITING_MSG])

        elif status == "terminated":
            self._revert_pending_commit()
            self.clear_pending_request(buffer=buffer)
            _set_waiting(buffer, False)
            self.reset_turn_state()
            self._clear_pending_a_prefix(buffer)
            self.finished = True

        elif status == "error":
            self._revert_pending_commit()
            self.clear_pending_request(buffer=buffer)
            _set_waiting(buffer, False)
            self.reset_turn_state()
            self._clear_pending_a_prefix(buffer)
            err_msg = result.get("error", "Unknown error")
            error_lines = []
            for line in str(err_msg).split("\n"):
                if line.startswith("Error: ") or line.startswith("[Error:"):
                    error_lines.append(line)
                else:
                    error_lines.append(f"Error: {line}")
            error_lines.extend(["Please prompt again to retry later.", "", WAITING_MSG])
            _append_block_to_buffer(buffer, error_lines)

    def handle_error(self, error):
        err_msg = (
            error.get("message", "Unknown error")
            if isinstance(error, dict)
            else str(error)
        )
        self.handle_response({"status": "error", "error": err_msg})


def _send_commit_prompt(raw_prompt, buffer):
    repo_path = _get_repo_path(buffer)
    project_root = repo_path or os.getcwd()
    if not repo_path:
        return

    perm = _commit_permission(project_root)
    perm_val = perm.strip().lower() if isinstance(perm, str) else "user-only"
    if perm_val == "deny":
        util.display_message(
            "Chat commits are disabled by project configuration (commit-permission = Deny).",
            error=True,
        )
        return

    try:
        assistant, regenerate, amend, refinement = _parse_commit_prompt_args(raw_prompt)
    except ValueError as e:
        util.display_message(str(e), error=True)
        return
    commit_ctx, _err = commit.prepare_commit(
        repo_path, amend=amend, regenerate=regenerate
    )
    if not commit_ctx:
        return
    commit_ctx["assistant"] = assistant

    if len(buffer) > 0 and (
        buffer[-1] in (WAITING_MSG, WELCOME_MSG) or "Waiting for prompt" in buffer[-1]
    ):
        buffer.options["modifiable"] = 1
        try:
            if len(buffer) == 1:
                buffer[:] = []
            else:
                del buffer[-1]
        finally:
            buffer.options["modifiable"] = 0

    req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
    h = get_handler(req_id)
    if isinstance(h, ChatChannelHandler):
        h.reset_turn_state()
        h.pending_commit_ctx = commit_ctx
        h.last_commit_options = {
            "amend": amend,
            "regenerate": regenerate,
            "assistant": assistant,
        }

    flags = []
    if amend:
        flags.append("-a")
    elif regenerate:
        flags.append("-r")
    if not assistant:
        flags.append("-n")
    tag = f"[Commit {' '.join(flags)}]" if flags else "[Commit]"
    display_prompt = f"{tag} {refinement}".strip() if refinement else tag

    last_line = buffer[-1] if len(buffer) > 0 else ""
    lines_to_add = []
    if last_line != "":
        lines_to_add.append("")
    for pl in display_prompt.split("\n"):
        lines_to_add.append(f"{Q_prefix}{pl}")
    lines_to_add.append("---")
    lines_to_add.append(_get_a_prefix())

    _write_to_buffer(buffer, lines_to_add)
    _set_waiting(buffer, True)

    diff_to_process = commit_ctx.get("diff_to_process", "")
    diff_omitted = len(diff_to_process) > MAX_CHAT_COMMIT_DIFF_CHARS
    staged_diff = "" if diff_omitted else diff_to_process

    verbose = False
    try:
        verbose = vim.eval("get(g:, 'vimini_thinking', 'on')") == "on"
    except Exception:
        verbose = True

    req = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "chat",
        "params": {
            "verbose": verbose,
            "prompt": refinement,
            "project_root": project_root,
            "commit_mode": True,
            "commit_amend": amend,
            "commit_regenerate": regenerate,
            "commit_diff": staged_diff,
            "commit_diff_stat": commit_ctx.get("diff_stat_output", ""),
            "commit_files": commit_ctx.get("commit_files", []),
            "commit_diff_omitted": diff_omitted,
        },
    }

    if not util.send_channel_request(req, False):
        if isinstance(h, ChatChannelHandler):
            h._revert_pending_commit()
        else:
            commit.revert_commit_prep(commit_ctx)
        _set_waiting(buffer, False)
        _append_block_to_buffer(
            buffer,
            [
                "Error: Agent channel is not open",
                "Please prompt again to retry later.",
                "",
                WAITING_MSG,
            ],
        )
    else:
        util.display_message("Commit request sent and waiting for chat response")


def _send_prompt(prompt, buffer):
    if prompt.startswith(":"):
        try:
            vim.command(prompt[1:])
        except Exception as e:
            util.display_message(f"Error: {e}", error=True)
        return

    if (
        prompt == "/commit"
        or prompt.startswith("/commit ")
        or prompt.startswith("/commit\n")
    ):
        commit_args = prompt[len("/commit") :].strip()
        _send_commit_prompt(commit_args, buffer)
        return

    if len(buffer) > 0 and (
        buffer[-1] in (WAITING_MSG, WELCOME_MSG) or "Waiting for prompt" in buffer[-1]
    ):
        buffer.options["modifiable"] = 1
        try:
            if len(buffer) == 1:
                buffer[:] = []
            else:
                del buffer[-1]
        finally:
            buffer.options["modifiable"] = 0

    req_id = _to_str(buffer.vars.get("vimini_job_id", ""))
    h = get_handler(req_id)
    if isinstance(h, ChatChannelHandler):
        h.reset_turn_state()

    last_line = buffer[-1] if len(buffer) > 0 else ""
    lines_to_add = []
    if last_line != "":
        lines_to_add.append("")

    prompt_lines = prompt.split("\n")
    for pl in prompt_lines:
        lines_to_add.append(f"{Q_prefix}{pl}")
    lines_to_add.append("---")
    lines_to_add.append(_get_a_prefix())

    _write_to_buffer(buffer, lines_to_add)

    _set_waiting(buffer, True)

    project_root = _get_project_root(buffer)
    verbose = False
    try:
        verbose = vim.eval("get(g:, 'vimini_thinking', 'on')") == "on"
    except Exception:
        verbose = True
    req = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "chat",
        "params": {
            "verbose": verbose,
            "prompt": prompt,
            "project_root": project_root,
        },
    }

    if not util.send_channel_request(req, False):
        _set_waiting(buffer, False)
        _append_block_to_buffer(
            buffer,
            [
                "Error: Agent channel is not open",
                "Please prompt again to retry later.",
                "",
                WAITING_MSG,
            ],
        )
    else:
        util.display_message("Command has been sent and waiting for chat response")


def chat():
    req_id = str(util.reserve_next_job_id("Chat"))

    util.new_split()
    buffer = vim.current.buffer
    buf_num = buffer.number
    buffer_name = f"[{req_id}] Vimini Chat"
    vim.command(f"file {buffer_name}")
    util.log_info(f"New chat in buffer <{buffer_name}>")

    buffer.options["buftype"] = "nofile"
    buffer.options["bufhidden"] = "wipe"
    buffer.options["filetype"] = "markdown"
    buffer.options["swapfile"] = 0
    buffer.options["modifiable"] = 0
    util.setup_highlights()
    vim.command("syntax match ViminiWaiting '^\\(Welcome.*\\|Waiting for prompt.*\\)'")
    vim.command("syntax match ViminiPrompt '^< .*'")
    vim.command("syntax match ViminiThinking '^T>.*'")
    vim.command("syntax match ViminiService '^Agent Requested: .*'")
    vim.command("syntax match ViminiAgentRequest '^Agent Request:.*'")
    vim.command("syntax match ViminiError '^\\(\\[Error:.*\\|Error:.*\\)'")
    vim.command("syntax match ViminiError '^Please prompt again to retry later.*'")
    vim.command(
        f"autocmd BufUnload <buffer> py3 from vimini.chat import _on_chat_buffer_closed; _on_chat_buffer_closed({buf_num})"
    )
    vim.command(
        f"nnoremap <buffer><silent> p :py3 from vimini.chat import _open_prompt_from_chat; _open_prompt_from_chat({buf_num})<CR>"
    )
    vim.command(
        f"nnoremap <buffer><silent> c :py3 from vimini.chat import _open_commit_prompt_from_chat; _open_commit_prompt_from_chat({buf_num})<CR>"
    )

    project_root = util.get_git_repo_root() or os.getcwd()
    buffer.vars["vimini_project_root"] = project_root
    buffer.vars["vimini_job_id"] = req_id
    _set_waiting(buffer, False)

    handler = ChatChannelHandler(req_id, buffer=buffer)
    register_handler(req_id, handler)

    _write_to_buffer(buffer, [WELCOME_MSG], clear=True)
    _open_prompt_window(req_id)
