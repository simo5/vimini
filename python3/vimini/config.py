import vim
import os
import json
import tempfile
import copy
from . import title, util
from vimini.common.util import (
    PROJECT_CONFIG_SCHEMA,
    load_project_data,
    save_project_data,
    create_default_project_data,
    get_project_data_file_path,
    get_project_name,
)
from vimini.common.config import (
    CHAT_INTERACTION_CHOICES,
    DEFAULT_CHAT_INTERACTION,
    CHAT_NOTIFICATION_CHOICES,
    DEFAULT_CHAT_NOTIFICATION,
    DEFAULT_MANAGE_TERMINAL_TITLE,
    DEFAULT_USE_STATEFUL_API,
    MIN_ANTHROPIC_THINKING_BUDGET_TOKENS,
    DEFAULT_REVIEW_MAX_TURNS,
    MIN_REVIEW_MAX_TURNS,
    MAX_REVIEW_MAX_TURNS,
    DEFAULT_WEB_FETCH_TIMEOUT,
    MIN_WEB_FETCH_TIMEOUT,
    MAX_WEB_FETCH_TIMEOUT,
    DEFAULT_WEB_FETCH_MAX_BYTES,
    MIN_WEB_FETCH_MAX_BYTES,
    MAX_WEB_FETCH_MAX_BYTES,
    DEFAULT_WEB_FETCH_ALLOW_HTTP,
    get_default_backend,
    get_global_chat_interaction,
    get_global_chat_notification,
    get_global_config,
    get_global_review_max_turns,
    normalize_review_max_turns,
    get_global_manage_terminal_title,
    get_global_use_stateful_api,
    get_global_web_fetch_timeout,
    get_global_web_fetch_max_bytes,
    get_global_web_fetch_allow_http,
    get_global_web_fetch_allowed_domains,
    get_global_web_fetch_blocked_domains,
    get_global_config_path,
    normalize_use_stateful_api,
    normalize_web_fetch_timeout,
    normalize_web_fetch_max_bytes,
    normalize_web_fetch_domains,
    parse_positive_int,
    save_global_config,
    set_global_config,
    strip_api_version,
    validate_global_config,
)

CONFIG_JSON_HELP_HEADER = """# Vimini Project Command Configuration
# Lines starting with '#' are comments and will be ignored when saving.
#
# You can configure commands in one of the following formats:
#
# 1. COMMAND (even with no options, a description is always required):
#    {
#      "command": "make test",
#      "description": "Run the project test suite"
#    }
#
# 2. ALTERNATIVE COMMANDS (all-or-nothing commands, agent selects one):
#    {
#      "alternatives": [
#        {"command": "cargo build", "description": "Debug build"},
#        {"command": "cargo build --release", "description": "Release build"}
#      ]
#    }
#
# 3. COMMAND WITH CONTROLLED OPTIONS AND ARGUMENTS:
#    {
#      "command": "pytest",
#      "description": "Run pytest suite",
#      "options": [
#        {
#          "name": "verbose",
#          "flag": "-v",
#          "type": "option",
#          "has_value": false,
#          "description": "Run tests with verbose output"
#        },
#        {
#          "name": "keyword",
#          "flag": "-k",
#          "type": "option",
#          "has_value": true,
#          "description": "Filter tests by keyword expression"
#        },
#        {
#          "name": "log_level",
#          "flag": "--log-level",
#          "type": "option",
#          "choices": ["DEBUG", "INFO", "WARNING", "ERROR"],
#          "description": "Set logging level"
#        },
#        {
#          "name": "test_path",
#          "type": "argument",
#          "description": "Target test file or test directory"
#        }
#      ]
#    }
#
"""

_VIMINI_PENDING_PROJECT_CONFIG = None
_VIMINI_ORIGINAL_PROJECT_CONFIG = None
_VIMINI_CONFIG_PROJECT_ROOT = None
_VIMINI_CONFIG_PROJECT_NAME = None
_JSON_EDITOR_STATE = {}

_VIMINI_PENDING_GLOBAL_CONFIG = None
_VIMINI_ORIGINAL_GLOBAL_CONFIG = None
_VIMINI_GLOBAL_CONFIG_PATH = None
_GLOBAL_CONFIG_LINE_MAP = {}


def _to_str(val):
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val) if val is not None else ""


def _vim_string(value):
    return json.dumps(_to_str(value))


def _add_mapped_line(lines, line_map, line, target=None):
    lines.append(line)
    if target is not None:
        line_map[len(lines)] = target


def _ordered_backend_fields(backend_cfg):
    fields = []
    for key in ("api", "api_key_file", "default_model"):
        if key in backend_cfg or key == "api":
            fields.append(key)
    if backend_cfg.get("api") in ("openai", "anthropic") or "base_url" in backend_cfg:
        fields.append("base_url")
    if backend_cfg.get("api") == "anthropic":
        for key in ("max_tokens", "thinking_budget_tokens"):
            if key not in fields:
                fields.append(key)
    for key in backend_cfg.keys():
        if key not in fields:
            fields.append(key)
    return fields


def _draw_global_config_listing(config_data, config_path=None):
    config_path = config_path or get_global_config_path()
    default_backend = get_default_backend(config_data)
    backends = config_data.get("backends", {})
    ui_cfg = config_data.get("ui", {})
    if not isinstance(ui_cfg, dict):
        ui_cfg = {}
    lines = []
    line_map = {}

    _add_mapped_line(lines, line_map, "| Vimini Global Configuration")
    _add_mapped_line(
        lines,
        line_map,
        "|----------------------------------------------------------------------",
    )
    _add_mapped_line(
        lines,
        line_map,
        "| <CR>/e: edit value | a: add backend | d: delete/clear | r: reset | q: close",
    )
    _add_mapped_line(lines, line_map, f"| File: {config_path}")
    _add_mapped_line(lines, line_map, "")
    _add_mapped_line(lines, line_map, "> GLOBAL OPTIONS")
    _add_mapped_line(
        lines,
        line_map,
        f"  default_backend = {default_backend or '(not set)'}",
        ("global", "default_backend"),
    )
    _add_mapped_line(lines, line_map, "    # Default model backend used at startup")
    raw_review_max_turns = config_data.get("review_max_turns")
    if raw_review_max_turns is not None:
        review_max_turns_disp = str(raw_review_max_turns)
    else:
        review_max_turns_disp = f"{DEFAULT_REVIEW_MAX_TURNS} (default)"
    _add_mapped_line(
        lines,
        line_map,
        f"  review_max_turns = {review_max_turns_disp}",
        ("global", "review_max_turns"),
    )
    _add_mapped_line(
        lines,
        line_map,
        "    # Maximum tool iteration limit for review agents (1-200)",
    )
    raw_chat_interaction = config_data.get("chat_interaction")
    if raw_chat_interaction:
        chat_interaction_disp = str(raw_chat_interaction)
    else:
        chat_interaction_disp = f"{DEFAULT_CHAT_INTERACTION} (default)"
    _add_mapped_line(
        lines,
        line_map,
        f"  chat_interaction = {chat_interaction_disp}",
        ("global", "chat_interaction"),
    )
    _add_mapped_line(
        lines,
        line_map,
        "    # Chat interaction mode for ViminiChat requests (Pop-up or inline)",
    )
    raw_chat_notification = config_data.get("chat_notification")
    if raw_chat_notification:
        chat_notification_disp = str(raw_chat_notification)
    else:
        chat_notification_disp = f"{DEFAULT_CHAT_NOTIFICATION} (default)"
    _add_mapped_line(
        lines,
        line_map,
        f"  chat_notification = {chat_notification_disp}",
        ("global", "chat_notification"),
    )
    _add_mapped_line(
        lines,
        line_map,
        "    # Notification when ViminiChat requires user action (Off, Terminal Bell, or aplay)",
    )
    raw_manage_title = config_data.get("manage_terminal_title")
    if raw_manage_title is not None:
        manage_title_disp = (
            "On" if get_global_manage_terminal_title(config_data) else "Off"
        )
    else:
        manage_title_disp = "Off (default)"
    _add_mapped_line(
        lines,
        line_map,
        f"  manage_terminal_title = {manage_title_disp}",
        ("global", "manage_terminal_title"),
    )
    _add_mapped_line(
        lines,
        line_map,
        "    # Manage Terminal Title when inside a project (On or Off)",
    )
    raw_use_stateful = config_data.get("use_stateful_api")
    if raw_use_stateful is not None:
        use_stateful_disp = "On" if get_global_use_stateful_api(config_data) else "Off"
    else:
        use_stateful_disp = "On (default)"
    _add_mapped_line(
        lines,
        line_map,
        f"  use_stateful_api = {use_stateful_disp}",
        ("global", "use_stateful_api"),
    )
    _add_mapped_line(
        lines,
        line_map,
        "    # Use stateful server-side chat APIs when supported (stores turns on provider servers; On or Off)",
    )
    raw_web_timeout = config_data.get("web_fetch_timeout")
    web_timeout_disp = (
        str(raw_web_timeout)
        if raw_web_timeout is not None
        else f"{DEFAULT_WEB_FETCH_TIMEOUT} (default)"
    )
    _add_mapped_line(
        lines,
        line_map,
        f"  web_fetch_timeout = {web_timeout_disp}",
        ("global", "web_fetch_timeout"),
    )
    _add_mapped_line(
        lines,
        line_map,
        f"    # Timeout in seconds for agent web queries ({MIN_WEB_FETCH_TIMEOUT}-{MAX_WEB_FETCH_TIMEOUT})",
    )
    raw_web_max_bytes = config_data.get("web_fetch_max_bytes")
    web_max_bytes_disp = (
        str(raw_web_max_bytes)
        if raw_web_max_bytes is not None
        else f"{DEFAULT_WEB_FETCH_MAX_BYTES} (default)"
    )
    _add_mapped_line(
        lines,
        line_map,
        f"  web_fetch_max_bytes = {web_max_bytes_disp}",
        ("global", "web_fetch_max_bytes"),
    )
    _add_mapped_line(
        lines,
        line_map,
        f"    # Maximum response bytes for agent web queries ({MIN_WEB_FETCH_MAX_BYTES}-{MAX_WEB_FETCH_MAX_BYTES})",
    )
    raw_web_allow_http = config_data.get("web_fetch_allow_http")
    if raw_web_allow_http is not None:
        web_allow_http_disp = (
            "On" if get_global_web_fetch_allow_http(config_data) else "Off"
        )
    else:
        web_allow_http_disp = "Off (default)"
    _add_mapped_line(
        lines,
        line_map,
        f"  web_fetch_allow_http = {web_allow_http_disp}",
        ("global", "web_fetch_allow_http"),
    )
    _add_mapped_line(
        lines,
        line_map,
        "    # Allow plain HTTP URLs in addition to HTTPS for agent web queries (On or Off)",
    )
    allowed_domains = get_global_web_fetch_allowed_domains(config_data)
    allowed_disp = ", ".join(allowed_domains) if allowed_domains else "(any)"
    _add_mapped_line(
        lines,
        line_map,
        f"  web_fetch_allowed_domains = {allowed_disp}",
        ("global", "web_fetch_allowed_domains"),
    )
    _add_mapped_line(
        lines,
        line_map,
        "    # Optional allowlist of domains/wildcards (e.g. docs.python.org, *.readthedocs.io)",
    )
    blocked_domains = get_global_web_fetch_blocked_domains(config_data)
    blocked_disp = ", ".join(blocked_domains) if blocked_domains else "(none)"
    _add_mapped_line(
        lines,
        line_map,
        f"  web_fetch_blocked_domains = {blocked_disp}",
        ("global", "web_fetch_blocked_domains"),
    )
    _add_mapped_line(
        lines,
        line_map,
        "    # Optional denylist of domains/wildcards always blocked for agent web queries",
    )
    if "active_backend" in config_data:
        active_backend = config_data.get("active_backend", "")
        _add_mapped_line(
            lines,
            line_map,
            f"  active_backend = {active_backend or '(not set)'}",
            ("global", "active_backend"),
        )
        _add_mapped_line(
            lines,
            line_map,
            "    # Deprecated setting (ignored); press d to delete",
        )
    _add_mapped_line(lines, line_map, "")
    _add_mapped_line(lines, line_map, "> UI PREFERENCES")

    from vimini.common.config import DEFAULT_UI_CONFIG

    ui_fields = [
        ("thinking_color", "Color for streamed thoughts (T> ...)"),
        ("prompt_color", "Color for chat user prompts (< ...)"),
        ("waiting_color", "Color for status and waiting messages"),
        ("service_color", "Color for agent service/tool execution notices"),
        ("error_color", "Color for error messages"),
        ("prompt_hint_color", "Color for prompt buffer hints"),
        ("agent_request_color", "Color for inline ViminiChat agent requests"),
    ]
    for field, desc in ui_fields:
        val = ui_cfg.get(field)
        val_str = (
            str(val)
            if val is not None and val != ""
            else f"{DEFAULT_UI_CONFIG.get(field, '')} (default)"
        )
        _add_mapped_line(
            lines,
            line_map,
            f"  {field} = {val_str}",
            ("ui", field),
        )
        if desc:
            _add_mapped_line(lines, line_map, f"    # {desc}")
    _add_mapped_line(lines, line_map, "")
    _add_mapped_line(lines, line_map, "> BACKENDS")

    if not isinstance(backends, dict) or not backends:
        _add_mapped_line(lines, line_map, "  (no backends configured)")
    else:
        for backend_name, backend_cfg in backends.items():
            if not isinstance(backend_cfg, dict):
                backend_cfg = {}
            _add_mapped_line(lines, line_map, "")
            marker = "*" if backend_name == default_backend else " "
            _add_mapped_line(
                lines,
                line_map,
                f"{marker} {backend_name}",
                ("backend", backend_name),
            )
            for field in _ordered_backend_fields(backend_cfg):
                value = backend_cfg.get(field)
                value_str = (
                    str(value) if value is not None and value != "" else "(not set)"
                )
                _add_mapped_line(
                    lines,
                    line_map,
                    f"    {field} = {value_str}",
                    ("backend_field", backend_name, field),
                )

    return lines, line_map


def _set_global_config_syntax():
    vim.command("syntax match ViminiConfigKey '^\\s*[a-zA-Z0-9_-]\\+\\ze\\s*='")
    vim.command("syntax match ViminiConfigValue '=\\s*\\zs.*$'")
    vim.command("syntax match ViminiConfigComment '^\\s*#.*$'")
    vim.command("syntax match ViminiConfigHeader '^|.*'")
    vim.command("syntax match ViminiConfigSection '^>.*'")
    vim.command("syntax match ViminiConfigBackend '^\\s*[ *] .*$'")
    vim.command("highlight default link ViminiConfigKey Identifier")
    vim.command("highlight default link ViminiConfigValue String")
    vim.command("highlight default link ViminiConfigComment Comment")
    vim.command("highlight default link ViminiConfigHeader Comment")
    vim.command("highlight default link ViminiConfigSection Title")
    vim.command("highlight default link ViminiConfigBackend Type")


def _get_global_target_at_cursor():
    try:
        line_num, _col = vim.current.window.cursor
        return _GLOBAL_CONFIG_LINE_MAP.get(line_num)
    except Exception:
        return None


def _refresh_global_config_buffer(win=None, line_num=None, col=None, buf_nr=None):
    global _GLOBAL_CONFIG_LINE_MAP
    target_buf = None
    if buf_nr:
        try:
            target_buf_nr = int(buf_nr)
            for b in vim.buffers:
                if b.number == target_buf_nr:
                    target_buf = b
                    break
        except Exception:
            pass

    if target_buf is None and win is not None:
        try:
            target_buf = win.buffer
        except Exception:
            pass

    if target_buf is None:
        for b in vim.buffers:
            if b.name and os.path.basename(b.name) == "ViminiGlobalConfig":
                target_buf = b
                break

    if target_buf is None:
        target_buf = vim.current.buffer

    lines, line_map = _draw_global_config_listing(
        _VIMINI_PENDING_GLOBAL_CONFIG or {}, _VIMINI_GLOBAL_CONFIG_PATH
    )
    _GLOBAL_CONFIG_LINE_MAP = line_map

    target_buf.options["readonly"] = False
    target_buf.options["modifiable"] = True
    try:
        target_buf[:] = lines
    finally:
        target_buf.options["modifiable"] = False
        target_buf.options["readonly"] = True

    for w in vim.windows:
        try:
            if w.buffer.number == target_buf.number:
                w.options["wrap"] = True
                if line_num is not None and col is not None:
                    w.cursor = (min(line_num, len(lines)), col)
        except Exception:
            pass
    vim.command("redraw")


def global_config_command():
    """Shows a guided editor for ~/.var/vimini/config.json."""
    global _VIMINI_PENDING_GLOBAL_CONFIG, _VIMINI_ORIGINAL_GLOBAL_CONFIG
    global _VIMINI_GLOBAL_CONFIG_PATH, _GLOBAL_CONFIG_LINE_MAP
    util.log_info("global_config_command()")
    try:
        config_path = get_global_config_path()
        data = get_global_config()
        _VIMINI_ORIGINAL_GLOBAL_CONFIG = copy.deepcopy(data)
        _VIMINI_PENDING_GLOBAL_CONFIG = copy.deepcopy(data)
        _VIMINI_GLOBAL_CONFIG_PATH = config_path
        lines, line_map = _draw_global_config_listing(data, config_path)
        _GLOBAL_CONFIG_LINE_MAP = line_map

        util.new_split()
        vim.command("file ViminiGlobalConfig")
        buf = vim.current.buffer
        buf[:] = lines
        buf.options["buftype"] = "nofile"
        buf.options["swapfile"] = False
        buf.options["modifiable"] = False
        buf.options["readonly"] = True
        try:
            vim.current.window.options["wrap"] = True
        except Exception:
            pass
        buf.vars["vimini_global_config_path"] = config_path
        title.update_title(buf)

        _set_global_config_syntax()
        vim.command(
            "nnoremap <buffer> <silent> <CR> :py3 from vimini.config import edit_global_config_option; edit_global_config_option()<CR>"
        )
        vim.command(
            "nnoremap <buffer> <silent> e :py3 from vimini.config import edit_global_config_option; edit_global_config_option()<CR>"
        )
        vim.command(
            "nnoremap <buffer> <silent> a :py3 from vimini.config import add_global_backend; add_global_backend()<CR>"
        )
        vim.command(
            "nnoremap <buffer> <silent> d :py3 from vimini.config import delete_or_clear_global_config_option; delete_or_clear_global_config_option()<CR>"
        )
        vim.command(
            "nnoremap <buffer> <silent> r :py3 from vimini.config import reset_global_config_options; reset_global_config_options()<CR>"
        )
        vim.command("nnoremap <buffer> <silent> q :q<CR>")
        vim.command(
            "autocmd BufUnload <buffer> :py3 from vimini.config import confirm_global_config; confirm_global_config()"
        )
        vim.current.window.cursor = (7, 2)
    except Exception as e:
        util.display_message(f"Error opening global configuration: {e}", error=True)


def edit_global_config_option():
    global _VIMINI_PENDING_GLOBAL_CONFIG
    try:
        target = _get_global_target_at_cursor()
        if _VIMINI_PENDING_GLOBAL_CONFIG is None or not target:
            util.display_message("No editable global configuration option selected.")
            return
        win = vim.current.window
        line_num, col = win.cursor
        backends = _VIMINI_PENDING_GLOBAL_CONFIG.setdefault("backends", {})
        kind = target[0]

        if kind == "global" and target[1] == "default_backend":
            names = list(backends.keys())
            current = get_default_backend(_VIMINI_PENDING_GLOBAL_CONFIG)
            prompt = f"Default backend ({', '.join(names)}): "
            new_val = _to_str(
                vim.eval(f"input({_vim_string(prompt)}, {_vim_string(current)})")
            ).strip()
            if new_val and new_val in backends:
                _VIMINI_PENDING_GLOBAL_CONFIG["default_backend"] = new_val
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(f"Set default backend to '{new_val}'.")
            elif new_val:
                util.display_message(
                    f"Backend '{new_val}' is not configured.", error=True
                )
            return

        if kind == "global" and target[1] == "review_max_turns":
            current = get_global_review_max_turns(_VIMINI_PENDING_GLOBAL_CONFIG)
            prompt = f"Review max turns ({MIN_REVIEW_MAX_TURNS}-{MAX_REVIEW_MAX_TURNS}, default {DEFAULT_REVIEW_MAX_TURNS}): "
            new_val_str = _to_str(
                vim.eval(f"input({_vim_string(prompt)}, {_vim_string(current)})")
            ).strip()
            if not new_val_str:
                _VIMINI_PENDING_GLOBAL_CONFIG.pop("review_max_turns", None)
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(
                    f"Reset 'review_max_turns' to default ({DEFAULT_REVIEW_MAX_TURNS})."
                )
                return
            try:
                parsed = normalize_review_max_turns(new_val_str)
                _VIMINI_PENDING_GLOBAL_CONFIG["review_max_turns"] = parsed
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(f"Set 'review_max_turns' to {parsed}.")
            except ValueError as e:
                util.display_message(str(e), error=True)
            return

        if kind == "global" and target[1] == "chat_interaction":
            current = get_global_chat_interaction(_VIMINI_PENDING_GLOBAL_CONFIG)
            idx = -1
            for i, c in enumerate(CHAT_INTERACTION_CHOICES):
                if current.lower() == c.lower():
                    idx = i
                    break
            next_val = CHAT_INTERACTION_CHOICES[
                (idx + 1) % len(CHAT_INTERACTION_CHOICES)
            ]
            _VIMINI_PENDING_GLOBAL_CONFIG["chat_interaction"] = next_val
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(f"Set 'chat_interaction' to '{next_val}'.")
            return

        if kind == "global" and target[1] == "chat_notification":
            current = get_global_chat_notification(_VIMINI_PENDING_GLOBAL_CONFIG)
            idx = -1
            for i, c in enumerate(CHAT_NOTIFICATION_CHOICES):
                if current.lower() == c.lower():
                    idx = i
                    break
            next_val = CHAT_NOTIFICATION_CHOICES[
                (idx + 1) % len(CHAT_NOTIFICATION_CHOICES)
            ]
            _VIMINI_PENDING_GLOBAL_CONFIG["chat_notification"] = next_val
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(f"Set 'chat_notification' to '{next_val}'.")
            return

        if kind == "global" and target[1] == "manage_terminal_title":
            current = get_global_manage_terminal_title(_VIMINI_PENDING_GLOBAL_CONFIG)
            next_val = not current
            _VIMINI_PENDING_GLOBAL_CONFIG["manage_terminal_title"] = next_val
            _refresh_global_config_buffer(win, line_num, col)
            disp = "On" if next_val else "Off"
            util.display_message(f"Set 'manage_terminal_title' to '{disp}'.")
            return

        if kind == "global" and target[1] == "use_stateful_api":
            current = get_global_use_stateful_api(_VIMINI_PENDING_GLOBAL_CONFIG)
            next_val = not current
            _VIMINI_PENDING_GLOBAL_CONFIG["use_stateful_api"] = next_val
            _refresh_global_config_buffer(win, line_num, col)
            disp = "On" if next_val else "Off"
            util.display_message(f"Set 'use_stateful_api' to '{disp}'.")
            return

        if kind == "global" and target[1] == "web_fetch_timeout":
            current = get_global_web_fetch_timeout(_VIMINI_PENDING_GLOBAL_CONFIG)
            prompt = (
                f"Web fetch timeout ({MIN_WEB_FETCH_TIMEOUT}-{MAX_WEB_FETCH_TIMEOUT}, "
                f"default {DEFAULT_WEB_FETCH_TIMEOUT}): "
            )
            new_val_str = _to_str(
                vim.eval(f"input({_vim_string(prompt)}, {_vim_string(current)})")
            ).strip()
            if not new_val_str:
                _VIMINI_PENDING_GLOBAL_CONFIG.pop("web_fetch_timeout", None)
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(
                    f"Reset 'web_fetch_timeout' to default ({DEFAULT_WEB_FETCH_TIMEOUT})."
                )
                return
            try:
                parsed = normalize_web_fetch_timeout(new_val_str)
                _VIMINI_PENDING_GLOBAL_CONFIG["web_fetch_timeout"] = parsed
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(f"Set 'web_fetch_timeout' to {parsed}.")
            except ValueError as e:
                util.display_message(str(e), error=True)
            return

        if kind == "global" and target[1] == "web_fetch_max_bytes":
            current = get_global_web_fetch_max_bytes(_VIMINI_PENDING_GLOBAL_CONFIG)
            prompt = (
                f"Web fetch max bytes ({MIN_WEB_FETCH_MAX_BYTES}-{MAX_WEB_FETCH_MAX_BYTES}, "
                f"default {DEFAULT_WEB_FETCH_MAX_BYTES}): "
            )
            new_val_str = _to_str(
                vim.eval(f"input({_vim_string(prompt)}, {_vim_string(current)})")
            ).strip()
            if not new_val_str:
                _VIMINI_PENDING_GLOBAL_CONFIG.pop("web_fetch_max_bytes", None)
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(
                    f"Reset 'web_fetch_max_bytes' to default ({DEFAULT_WEB_FETCH_MAX_BYTES})."
                )
                return
            try:
                parsed = normalize_web_fetch_max_bytes(new_val_str)
                _VIMINI_PENDING_GLOBAL_CONFIG["web_fetch_max_bytes"] = parsed
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(f"Set 'web_fetch_max_bytes' to {parsed}.")
            except ValueError as e:
                util.display_message(str(e), error=True)
            return

        if kind == "global" and target[1] == "web_fetch_allow_http":
            current = get_global_web_fetch_allow_http(_VIMINI_PENDING_GLOBAL_CONFIG)
            next_val = not current
            _VIMINI_PENDING_GLOBAL_CONFIG["web_fetch_allow_http"] = next_val
            _refresh_global_config_buffer(win, line_num, col)
            disp = "On" if next_val else "Off"
            util.display_message(f"Set 'web_fetch_allow_http' to '{disp}'.")
            return

        if kind == "global" and target[1] in (
            "web_fetch_allowed_domains",
            "web_fetch_blocked_domains",
        ):
            field = target[1]
            getter = (
                get_global_web_fetch_allowed_domains
                if field == "web_fetch_allowed_domains"
                else get_global_web_fetch_blocked_domains
            )
            current = ", ".join(getter(_VIMINI_PENDING_GLOBAL_CONFIG))
            prompt = f"{field} (comma-separated, empty to clear): "
            new_val_str = _to_str(
                vim.eval(f"input({_vim_string(prompt)}, {_vim_string(current)})")
            ).strip()
            if not new_val_str:
                _VIMINI_PENDING_GLOBAL_CONFIG.pop(field, None)
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(f"Cleared '{field}'.")
                return
            try:
                parsed = normalize_web_fetch_domains(new_val_str, field_name=field)
                _VIMINI_PENDING_GLOBAL_CONFIG[field] = parsed
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(f"Set '{field}' to {', '.join(parsed)}.")
            except ValueError as e:
                util.display_message(str(e), error=True)
            return

        if kind == "global" and target[1] == "active_backend":
            util.display_message(
                "active_backend is deprecated and ignored; press 'd' to delete it."
            )
            return

        if kind == "ui":
            field = target[1]
            from vimini.common.config import DEFAULT_UI_CONFIG

            ui_cfg = _VIMINI_PENDING_GLOBAL_CONFIG.setdefault("ui", {})
            current = ui_cfg.get(field, "")
            default_val = DEFAULT_UI_CONFIG.get(field, "")
            prompt = f"{field} (default: {default_val}): "
            new_val = _to_str(
                vim.eval(f"input({_vim_string(prompt)}, {_vim_string(current)})")
            ).strip()
            if not new_val:
                ui_cfg.pop(field, None)
            else:
                ui_cfg[field] = new_val
            _refresh_global_config_buffer(win, line_num, col)
            val_disp = new_val if new_val else f"{default_val} (default)"
            util.display_message(f"Set 'ui.{field}' to '{val_disp}'.")
            return

        if kind == "backend_field":
            backend_name, field = target[1], target[2]
            backend_cfg = backends.setdefault(backend_name, {})
            current = backend_cfg.get(field, "")
            prompt = f"{backend_name}.{field}: "
            new_val = _to_str(
                vim.eval(f"input({_vim_string(prompt)}, {_vim_string(current)})")
            ).strip()
            if not new_val:
                if field == "api":
                    util.display_message("Backend api cannot be empty.", error=True)
                    return
                backend_cfg.pop(field, None)
            else:
                if field == "base_url":
                    # The API version is applied by the backend, so it is never
                    # stored as part of the configured base URL.
                    new_val = strip_api_version(new_val)
                elif field == "use_stateful_api":
                    new_val = normalize_use_stateful_api(
                        new_val,
                        field_label=f"Backend '{backend_name}' 'use_stateful_api'",
                    )
                elif field in ("max_tokens", "thinking_budget_tokens"):
                    new_val = parse_positive_int(
                        new_val, field, backend_name=backend_name
                    )
                    if (
                        field == "thinking_budget_tokens"
                        and new_val < MIN_ANTHROPIC_THINKING_BUDGET_TOKENS
                    ):
                        raise ValueError(
                            f"Backend '{backend_name}' 'thinking_budget_tokens' ({new_val}) "
                            f"must be at least {MIN_ANTHROPIC_THINKING_BUDGET_TOKENS}"
                        )
                backend_cfg[field] = new_val
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(f"Updated '{backend_name}.{field}'.")
            return

        if kind == "backend":
            backend_name = target[1]
            new_name = _to_str(
                vim.eval(f"input('Backend name: ', {_vim_string(backend_name)})")
            ).strip()
            if new_name and new_name != backend_name:
                if new_name in backends:
                    util.display_message(
                        f"Backend '{new_name}' already exists.", error=True
                    )
                    return
                backends[new_name] = backends.pop(backend_name)
                if get_default_backend(_VIMINI_PENDING_GLOBAL_CONFIG) == backend_name:
                    _VIMINI_PENDING_GLOBAL_CONFIG["default_backend"] = new_name
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(
                    f"Renamed backend '{backend_name}' to '{new_name}'."
                )
    except Exception as e:
        util.display_message(f"Error editing global configuration: {e}", error=True)


def add_global_backend():
    global _VIMINI_PENDING_GLOBAL_CONFIG
    try:
        if _VIMINI_PENDING_GLOBAL_CONFIG is None:
            util.display_message(
                "Global configuration editor is not active.", error=True
            )
            return
        backends = _VIMINI_PENDING_GLOBAL_CONFIG.setdefault("backends", {})
        name = _to_str(vim.eval("input('Backend name: ')")).strip()
        if not name:
            return
        if name in backends:
            util.display_message(f"Backend '{name}' already exists.", error=True)
            return
        api = (
            _to_str(
                vim.eval("input('API type [genai/openai/anthropic]: ', 'openai')")
            ).strip()
            or "openai"
        )
        default_model = _to_str(vim.eval("input('Default model: ')")).strip()
        api_key_file = _to_str(vim.eval("input('API key file: ')")).strip()
        backend_cfg = {"api": api}
        if api_key_file:
            backend_cfg["api_key_file"] = api_key_file
        if default_model:
            backend_cfg["default_model"] = default_model
        if api in ("openai", "anthropic"):
            base_url = strip_api_version(
                _to_str(vim.eval("input('Base URL (no API version suffix): ')")).strip()
            )
            if base_url:
                backend_cfg["base_url"] = base_url
        backends[name] = backend_cfg
        if not _VIMINI_PENDING_GLOBAL_CONFIG.get("default_backend"):
            _VIMINI_PENDING_GLOBAL_CONFIG["default_backend"] = name
        _refresh_global_config_buffer(vim.current.window, *vim.current.window.cursor)
        util.display_message(f"Added backend '{name}'.")
    except Exception as e:
        util.display_message(f"Error adding backend: {e}", error=True)


def prompt_delete_backend_dialog(backend_name):
    """
    Asks the user via a dialog if they want to delete a backend configuration.
    Returns True if user confirmed, False otherwise.
    """
    popup_content = [
        f"Delete backend '{backend_name}'?",
        "This configuration will be permanently removed.",
        "",
        "---",
        "Confirm deletion? [y/n]",
    ]
    try:
        answer = util.prompt_popup_choice(
            popup_content, title=" Delete Backend ", valid_keys=("y", "n")
        )
        return answer == "y"
    except Exception as e:
        util.log_info(f"Popup creation failed: {e}")
        return False


def delete_or_clear_global_config_option():
    global _VIMINI_PENDING_GLOBAL_CONFIG
    try:
        target = _get_global_target_at_cursor()
        if _VIMINI_PENDING_GLOBAL_CONFIG is None or not target:
            util.display_message("No global configuration option selected.")
            return
        win = vim.current.window
        line_num, col = win.cursor
        backends = _VIMINI_PENDING_GLOBAL_CONFIG.setdefault("backends", {})
        if target[0] == "ui":
            field = target[1]
            ui_cfg = _VIMINI_PENDING_GLOBAL_CONFIG.get("ui")
            if isinstance(ui_cfg, dict):
                ui_cfg.pop(field, None)
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(f"Reset 'ui.{field}' to default.")
            return
        kind = target[0]
        if kind == "backend_field":
            backend_name, field = target[1], target[2]
            if field == "api":
                util.display_message("Backend api cannot be cleared.", error=True)
                return
            backends.setdefault(backend_name, {}).pop(field, None)
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(f"Cleared '{backend_name}.{field}'.")
        elif kind == "backend":
            backend_name = target[1]
            if len(backends) <= 1:
                util.display_message(
                    "Cannot delete the last configured backend.", error=True
                )
                return
            if prompt_delete_backend_dialog(backend_name):
                default_before = get_default_backend(_VIMINI_PENDING_GLOBAL_CONFIG)
                backends.pop(backend_name, None)
                if default_before == backend_name:
                    _VIMINI_PENDING_GLOBAL_CONFIG["default_backend"] = next(
                        iter(backends.keys())
                    )
                _refresh_global_config_buffer(win, line_num, col)
                util.display_message(f"Deleted backend '{backend_name}'.")
        elif kind == "global" and target[1] == "active_backend":
            if "default_backend" not in _VIMINI_PENDING_GLOBAL_CONFIG:
                _VIMINI_PENDING_GLOBAL_CONFIG["default_backend"] = get_default_backend(
                    _VIMINI_PENDING_GLOBAL_CONFIG
                )
            _VIMINI_PENDING_GLOBAL_CONFIG.pop("active_backend", None)
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message("Deleted 'active_backend' from configuration.")
        elif kind == "global" and target[1] == "review_max_turns":
            _VIMINI_PENDING_GLOBAL_CONFIG.pop("review_max_turns", None)
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(
                f"Reset 'review_max_turns' to default ({DEFAULT_REVIEW_MAX_TURNS})."
            )
        elif kind == "global" and target[1] == "chat_interaction":
            _VIMINI_PENDING_GLOBAL_CONFIG["chat_interaction"] = DEFAULT_CHAT_INTERACTION
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(
                f"Reset 'chat_interaction' to default ('{DEFAULT_CHAT_INTERACTION}')."
            )
        elif kind == "global" and target[1] == "chat_notification":
            _VIMINI_PENDING_GLOBAL_CONFIG["chat_notification"] = (
                DEFAULT_CHAT_NOTIFICATION
            )
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(
                f"Reset 'chat_notification' to default ('{DEFAULT_CHAT_NOTIFICATION}')."
            )
        elif kind == "global" and target[1] == "manage_terminal_title":
            _VIMINI_PENDING_GLOBAL_CONFIG["manage_terminal_title"] = (
                DEFAULT_MANAGE_TERMINAL_TITLE
            )
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message("Reset 'manage_terminal_title' to default ('Off').")
        elif kind == "global" and target[1] == "use_stateful_api":
            _VIMINI_PENDING_GLOBAL_CONFIG["use_stateful_api"] = DEFAULT_USE_STATEFUL_API
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message("Reset 'use_stateful_api' to default ('On').")
        elif kind == "global" and target[1] == "web_fetch_timeout":
            _VIMINI_PENDING_GLOBAL_CONFIG.pop("web_fetch_timeout", None)
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(
                f"Reset 'web_fetch_timeout' to default ({DEFAULT_WEB_FETCH_TIMEOUT})."
            )
        elif kind == "global" and target[1] == "web_fetch_max_bytes":
            _VIMINI_PENDING_GLOBAL_CONFIG.pop("web_fetch_max_bytes", None)
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(
                f"Reset 'web_fetch_max_bytes' to default ({DEFAULT_WEB_FETCH_MAX_BYTES})."
            )
        elif kind == "global" and target[1] == "web_fetch_allow_http":
            _VIMINI_PENDING_GLOBAL_CONFIG["web_fetch_allow_http"] = (
                DEFAULT_WEB_FETCH_ALLOW_HTTP
            )
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message("Reset 'web_fetch_allow_http' to default ('Off').")
        elif kind == "global" and target[1] in (
            "web_fetch_allowed_domains",
            "web_fetch_blocked_domains",
        ):
            field = target[1]
            _VIMINI_PENDING_GLOBAL_CONFIG.pop(field, None)
            _refresh_global_config_buffer(win, line_num, col)
            util.display_message(f"Cleared '{field}'.")
        else:
            util.display_message(
                "default_backend cannot be cleared; select another backend instead."
            )
    except Exception as e:
        util.display_message(f"Error updating global configuration: {e}", error=True)


def _get_key_for_line(line):
    if not line:
        return None
    trimmed = line.strip()
    if trimmed.startswith("|") or trimmed.startswith(">"):
        return None
    for key in PROJECT_CONFIG_SCHEMA.keys():
        if (
            trimmed.startswith(f"{key} ")
            or trimmed.startswith(f"{key}=")
            or trimmed.startswith(f"{key}:")
            or trimmed == key
        ):
            return key
    if _VIMINI_PENDING_PROJECT_CONFIG:
        for key in _VIMINI_PENDING_PROJECT_CONFIG.keys():
            if (
                trimmed.startswith(f"{key} ")
                or trimmed.startswith(f"{key}=")
                or trimmed.startswith(f"{key}:")
                or trimmed == key
            ):
                return key
    return None


def _find_key_at_or_above(buf, line_num):
    idx = line_num - 1
    while idx >= 0:
        line = buf[idx]
        trimmed = line.strip()
        if trimmed.startswith(">") or trimmed.startswith("|"):
            return None
        key = _get_key_for_line(line)
        if key:
            return key
        idx -= 1
    return None


def _truncate_72(line):
    return line[:72] if len(line) > 72 else line


def _integer_range_hint(min_val, max_val):
    """Builds a human readable range hint from schema bounds."""
    if min_val is not None and max_val is not None:
        return f" between {min_val} and {max_val}"
    if min_val is not None:
        return f" greater than or equal to {min_val}"
    if max_val is not None:
        return f" less than or equal to {max_val}"
    return ""


def _format_command_tree(key, val, default_desc=""):
    lines = []
    if isinstance(val, str) and val.strip():
        if val.strip().startswith("{"):
            try:
                parsed_json = json.loads(val)
                if isinstance(parsed_json, dict):
                    val = parsed_json
                else:
                    val = {"command": val.strip(), "description": ""}
            except Exception:
                val = {"command": val.strip(), "description": ""}
        else:
            val = {"command": val.strip(), "description": ""}

    from vimini.common.util import parse_tool_command_config

    parsed = parse_tool_command_config(val)
    if not parsed:
        lines.append(f"  {key} = (not set)")
        if default_desc:
            lines.append(f"    # {default_desc}")
        return lines

    cmd_type = parsed.get("type")
    if cmd_type == "alternatives":
        lines.append(f"  {key} = (alternatives)")
        desc = parsed.get("description", "")
        alts = parsed.get("alternatives", [])
        has_alts = bool(alts)
        if (
            desc
            and desc
            != "Select one of the configured alternative commands (all-or-nothing)"
        ):
            prefix = "├── " if has_alts else "└── "
            lines.append(f"    {prefix}description: {desc}")
        for i, alt in enumerate(alts):
            prefix = "└── " if i == len(alts) - 1 else "├── "
            c = alt.get("command", "")
            d = alt.get("description", "")
            alt_str = f"{c}: {d}" if d else c
            lines.append(f"    {prefix}{alt_str}")
        return lines

    base_cmd = parsed.get("command", "")
    lines.append(f"  {key} = {base_cmd}")
    desc = parsed.get("description", "")
    options = parsed.get("options", [])

    has_options = bool(options)
    if desc:
        prefix = "├── " if has_options else "└── "
        lines.append(f"    {prefix}description: {desc}")
    elif not has_options:
        lines.append("    └── description: (none)")

    if has_options:
        lines.append("    └── options:")
        for i, opt in enumerate(options):
            prefix = "└── " if i == len(options) - 1 else "├── "
            opt_type = opt.get("type", "option")
            opt_name = opt.get("name", "")
            opt_flag = opt.get("flag", "")
            opt_desc = opt.get("description", "")
            choices = opt.get("choices")
            has_val = opt.get("has_value", False)
            required = opt.get("required", False)

            req_str = " [required]" if required else ""
            if opt_type == "option":
                if has_val:
                    choices_str = f" [{', '.join(choices)}]" if choices else " <val>"
                    spec = f"{opt_name} ({opt_flag}{choices_str}){req_str}"
                else:
                    spec = f"{opt_name} ({opt_flag}){req_str}"
            else:
                choices_str = f" [{', '.join(choices)}]" if choices else ""
                spec = f"{opt_name} (arg{choices_str}){req_str}"

            line_str = (
                f"        {prefix}{spec}: {opt_desc}"
                if opt_desc
                else f"        {prefix}{spec}"
            )
            lines.append(line_str)

    return lines


def _draw_config_listing(project_name, project_root, config_data, metadata_data):
    file_path = get_project_data_file_path(start_dir=project_root) or "(not saved)"
    context_files_count = len(metadata_data.get("files", []))
    version = metadata_data.get("version", "0.1")

    buffer_lines = [
        f"| Vimini Project Configuration: {project_name}",
        "|----------------------------------------------------------------------",
        "| <CR>/e: edit value | d: clear/unset | r: reset | q: close",
        f"| File: {file_path}",
        f"| Root: {project_root}",
        "",
        "> CONFIGURATION OPTIONS",
    ]

    all_keys = list(PROJECT_CONFIG_SCHEMA.keys())
    for k in config_data.keys():
        if k not in all_keys:
            all_keys.append(k)

    for key in all_keys:
        val = config_data.get(key)
        schema_info = PROJECT_CONFIG_SCHEMA.get(key, {})
        desc = schema_info.get("description", "")
        if key.endswith("-command") or (isinstance(val, dict) and "command" in val):
            buffer_lines.extend(_format_command_tree(key, val, desc))
        else:
            val_str = str(val) if val is not None else "(not set)"
            buffer_lines.append(f"  {key} = {val_str}")
            if desc:
                buffer_lines.append(f"    # {desc}")

    buffer_lines.extend(
        [
            "",
            "> PROJECT METADATA (Read-Only)",
            f"  version = {version}",
            f"  context files = {context_files_count} file(s) tracked",
        ]
    )

    return buffer_lines


def prompt_reset_config_dialog(reason=None):
    """
    Asks the user via a dialog if they want to reset and generate a new config
    when the configuration fails to load.
    Returns True if user confirmed, False otherwise.
    """
    popup_content = ["Failed to load project configuration.", ""]
    if reason:
        clean_reason = str(reason).strip().replace("\n", " ")
        if len(clean_reason) > 60:
            clean_reason = clean_reason[:57] + "..."
        popup_content.append(f"Error: {clean_reason}")
        popup_content.append("")
    popup_content.extend(
        ["Reset and generate a new config?", "", "---", "Reset configuration? [y/n]"]
    )
    confirmed = False
    try:
        answer = util.prompt_popup_choice(
            popup_content, title=" Reset Configuration ", valid_keys=("y", "n")
        )
        confirmed = answer == "y"
    except Exception as e:
        util.log_info(f"Popup creation failed, falling back to confirm dialog: {e}")
        try:
            prompt_msg = (
                "Failed to load project configuration. Reset and generate a new config?"
            )
            res = vim.eval(f"confirm('{prompt_msg}', \"&Yes\\n&No\", 2)")
            confirmed = int(res) == 1
        except Exception as e2:
            util.log_info(f"Fallback confirm dialog failed: {e2}")
            confirmed = False

    return confirmed


def load_project_config_or_prompt(project_root=None, project_name=None):
    try:
        return load_project_data(project_name=project_name, start_dir=project_root)
    except Exception as e:
        util.log_info(f"Project configuration failed to load: {e}")
        if prompt_reset_config_dialog(reason=str(e)):
            new_data = create_default_project_data()
            if save_project_data(
                new_data, project_name=project_name, start_dir=project_root
            ):
                util.display_message(
                    "Project configuration reset and generated anew.", history=True
                )
            else:
                util.display_message(
                    "Failed to save newly generated configuration.", error=True
                )
            return new_data
        raise


def config_command():
    """
    Shows a new buffer with guided project configuration options.
    """
    global _VIMINI_PENDING_PROJECT_CONFIG, _VIMINI_ORIGINAL_PROJECT_CONFIG
    global _VIMINI_CONFIG_PROJECT_ROOT, _VIMINI_CONFIG_PROJECT_NAME
    util.log_info("config_command()")
    try:
        current_path = os.path.realpath(vim.eval("getcwd()"))
        project_root = util.get_git_repo_root() or current_path
        project_name = util.get_git_repo_name() or get_project_name(project_root)

        try:
            data = load_project_config_or_prompt(
                project_root=project_root, project_name=project_name
            )
        except Exception:
            util.display_message("Project configuration loading aborted.", history=True)
            return

        config_dict = data.get("configuration", {})
        if not isinstance(config_dict, dict):
            config_dict = {}

        _VIMINI_ORIGINAL_PROJECT_CONFIG = dict(config_dict)
        _VIMINI_PENDING_PROJECT_CONFIG = dict(config_dict)
        _VIMINI_CONFIG_PROJECT_ROOT = project_root
        _VIMINI_CONFIG_PROJECT_NAME = project_name

        buffer_lines = _draw_config_listing(
            project_name, project_root, _VIMINI_PENDING_PROJECT_CONFIG, data
        )

        util.new_split()
        vim.command("file ViminiProjectConfig")
        buf = vim.current.buffer
        buf[:] = buffer_lines

        buf.options["buftype"] = "nofile"
        buf.options["swapfile"] = False
        buf.options["modifiable"] = False
        buf.options["readonly"] = True
        try:
            vim.current.window.options["wrap"] = True
        except Exception:
            pass
        buf.vars["vimini_config_root"] = project_root
        buf.vars["vimini_config_name"] = project_name
        title.update_title(buf)

        # Syntax highlights
        vim.command("syntax match ViminiConfigKey '^\\s*[a-zA-Z0-9_-]\\+\\ze\\s*='")
        vim.command("syntax match ViminiConfigValue '=\\s*\\zs.*$'")
        vim.command("syntax match ViminiConfigComment '^\\s*#.*$'")
        vim.command("syntax match ViminiConfigHeader '^|.*'")
        vim.command("syntax match ViminiConfigSection '^>.*'")
        vim.command("syntax match ViminiConfigTree '^\\s*[│├└─].*$'")
        vim.command("highlight default link ViminiConfigKey Identifier")
        vim.command("highlight default link ViminiConfigValue String")
        vim.command("highlight default link ViminiConfigComment Comment")
        vim.command("highlight default link ViminiConfigHeader Comment")
        vim.command("highlight default link ViminiConfigTree SpecialComment")
        vim.command("highlight default link ViminiConfigSection Title")

        # Key mappings
        vim.command(
            "nnoremap <buffer> <silent> <CR> :py3 from vimini.config import edit_config_option; edit_config_option()<CR>"
        )
        vim.command(
            "nnoremap <buffer> <silent> e :py3 from vimini.config import edit_config_option; edit_config_option()<CR>"
        )
        vim.command(
            "nnoremap <buffer> <silent> d :py3 from vimini.config import clear_config_option; clear_config_option()<CR>"
        )
        vim.command(
            "nnoremap <buffer> <silent> r :py3 from vimini.config import reset_config_options; reset_config_options()<CR>"
        )
        vim.command("nnoremap <buffer> <silent> q :q<CR>")
        vim.command(
            "autocmd BufUnload <buffer> :py3 from vimini.config import confirm_project_config; confirm_project_config()"
        )

        # Place cursor on first configuration option
        vim.current.window.cursor = (8, 2)

    except Exception as e:
        util.display_message(f"Error opening project configuration: {e}", error=True)


def edit_config_option():
    global _VIMINI_PENDING_PROJECT_CONFIG
    try:
        buf = vim.current.buffer
        win = vim.current.window
        line_num, col = win.cursor
        line = buf[line_num - 1]
        key = _find_key_at_or_above(buf, line_num)

        if key and key.endswith("-command"):
            edit_config_as_json()
            return

        if not key:
            util.display_message(
                "No editable configuration option selected on this line."
            )
            return

        schema_info = PROJECT_CONFIG_SCHEMA.get(key, {})
        schema_type = schema_info.get("type")
        current_val = _VIMINI_PENDING_PROJECT_CONFIG.get(key)

        if schema_type == "boolean":
            if isinstance(current_val, bool):
                cur_bool = current_val
            elif isinstance(current_val, str):
                cur_bool = current_val.strip().lower() in ("true", "1", "yes", "on")
            elif current_val is None:
                cur_bool = bool(schema_info.get("default", False))
            else:
                cur_bool = bool(current_val)

            new_bool = not cur_bool
            _VIMINI_PENDING_PROJECT_CONFIG[key] = new_bool
            _refresh_config_buffer(win, line_num, col)
            util.display_message(f"Set '{key}' to {repr(new_bool)}")
            return

        if schema_type == "choice" or key.endswith("-permission"):
            choices = schema_info.get("choices", ["Ask", "Allow", "Deny"])
            default_val = schema_info.get("default", "Ask")
            cur_choice = current_val if current_val is not None else default_val

            idx = -1
            for i, c in enumerate(choices):
                if str(cur_choice).strip().lower() == str(c).strip().lower():
                    idx = i
                    break

            if idx == -1:
                next_val = choices[0]
            else:
                next_val = choices[(idx + 1) % len(choices)]

            _VIMINI_PENDING_PROJECT_CONFIG[key] = next_val
            _refresh_config_buffer(win, line_num, col)
            util.display_message(f"Set '{key}' to {repr(next_val)}")
            return

        if schema_type == "integer":
            cur_str = (
                str(current_val)
                if current_val is not None
                else str(schema_info.get("default") or "")
            )
            safe_prompt = f"Enter value for {key}: ".replace("'", "''")
            safe_default = cur_str.replace("'", "''")
            new_val = vim.eval(f"input('{safe_prompt}', '{safe_default}')")

            if new_val is None:
                return

            new_val_str = _to_str(new_val).strip()
            if not new_val_str:
                util.display_message("Edit cancelled.")
                return

            min_val = schema_info.get("min")
            max_val = schema_info.get("max")
            error_msg = (
                f"Invalid '{key}': must be a positive integer"
                f"{_integer_range_hint(min_val, max_val)}."
            )

            try:
                parsed_val = int(new_val_str)
            except (ValueError, TypeError):
                util.display_message(error_msg, error=True)
                return

            if (min_val is not None and parsed_val < min_val) or (
                max_val is not None and parsed_val > max_val
            ):
                util.display_message(error_msg, error=True)
                return

            _VIMINI_PENDING_PROJECT_CONFIG[key] = parsed_val
            _refresh_config_buffer(win, line_num, col)
            val_display = (
                repr(parsed_val)
                if _VIMINI_PENDING_PROJECT_CONFIG[key] is not None
                else "(not set)"
            )
            util.display_message(f"Set '{key}' to {val_display}")
            return

        if isinstance(current_val, (dict, list)):
            edit_config_as_json()
            return

        if current_val is None:
            cur_str = str(schema_info.get("default") or "")
        else:
            cur_str = str(current_val)

        safe_prompt = f"Enter value for {key}: ".replace("'", "''")
        safe_default = cur_str.replace("'", "''")
        new_val = vim.eval(f"input('{safe_prompt}', '{safe_default}')")

        if new_val is None:
            return

        new_val_str = new_val.strip()
        if not new_val_str:
            util.display_message("Edit cancelled.")
            return
        else:
            if (new_val_str.startswith("{") and new_val_str.endswith("}")) or (
                new_val_str.startswith("[") and new_val_str.endswith("]")
            ):
                try:
                    _VIMINI_PENDING_PROJECT_CONFIG[key] = json.loads(new_val_str)
                except Exception:
                    _VIMINI_PENDING_PROJECT_CONFIG[key] = new_val_str
            else:
                _VIMINI_PENDING_PROJECT_CONFIG[key] = new_val_str

        _refresh_config_buffer(win, line_num, col)
        val_display = (
            repr(_VIMINI_PENDING_PROJECT_CONFIG[key])
            if _VIMINI_PENDING_PROJECT_CONFIG[key] is not None
            else "(not set)"
        )
        util.display_message(f"Set '{key}' to {val_display}")

    except Exception as e:
        util.display_message(f"Error editing configuration option: {e}", error=True)


def edit_config_as_json():
    global _VIMINI_PENDING_PROJECT_CONFIG
    global _JSON_EDITOR_STATE
    try:
        buf = vim.current.buffer
        win = vim.current.window
        line_num, col = win.cursor
        key = _find_key_at_or_above(buf, line_num)

        if not key:
            util.display_message(
                "No editable configuration option selected on this line."
            )
            return

        config_buf_nr = buf.number
        current_val = _VIMINI_PENDING_PROJECT_CONFIG.get(key)
        if key.endswith("-command"):
            is_empty = False
            if current_val is None:
                is_empty = True
            elif isinstance(current_val, str) and not current_val.strip():
                is_empty = True
            elif (
                isinstance(current_val, dict)
                and not current_val.get("command")
                and not current_val.get("alternatives")
            ):
                is_empty = True

            if is_empty:
                if key == "build-command":
                    default_cmd = "make"
                    default_desc = "Build the project"
                elif key == "format-command":
                    default_cmd = "make format"
                    default_desc = "Format project code"
                else:
                    default_cmd = "make test"
                    default_desc = "Run project tests"
                val_to_edit = {"command": default_cmd, "description": default_desc}
            elif isinstance(current_val, str):
                val_to_edit = {"command": current_val, "description": ""}
            elif isinstance(current_val, dict):
                val_to_edit = dict(current_val)
                if "command" in val_to_edit and "description" not in val_to_edit:
                    val_to_edit["description"] = ""
            elif isinstance(current_val, list):
                val_to_edit = list(current_val)
            else:
                val_to_edit = {"command": str(current_val), "description": ""}
        else:
            if current_val is None:
                val_to_edit = {}
            elif isinstance(current_val, (dict, list)):
                val_to_edit = current_val
            else:
                val_to_edit = current_val

        json_body = json.dumps(val_to_edit, indent=2) + "\n"
        initial_content = CONFIG_JSON_HELP_HEADER + "\n" + json_body

        with tempfile.NamedTemporaryFile(
            mode="w+", delete=False, encoding="utf-8", suffix=".config"
        ) as f:
            f.write(initial_content)
            tmp_filename = f.name

        _JSON_EDITOR_STATE = {
            "key": key,
            "tmp_filename": tmp_filename,
            "initial_content": initial_content,
            "last_error_content": None,
            "config_buf_nr": config_buf_nr,
            "config_line_num": line_num,
            "config_col": col,
        }

        util.new_split("horizontal")
        vim.command(f"silent edit {tmp_filename.replace(' ', '\\\\ ')}")
        json_buf = vim.current.buffer
        json_buf.options["filetype"] = "config"
        json_buf.options["bufhidden"] = "wipe"
        json_buf.vars["vimini_config_key"] = key
        json_buf.vars["vimini_config_tmp_file"] = tmp_filename
        json_buf.vars["vimini_config_buf_nr"] = int(config_buf_nr)
        title.update_title(json_buf)
        vim.command("syntax match Comment '^\\s*#.*$'")
        vim.command(
            "autocmd BufWritePost <buffer> py3 from vimini.config import finalize_json_config; finalize_json_config(is_wipeout=False)"
        )
        vim.command(
            "autocmd BufWipeout <buffer> py3 from vimini.config import finalize_json_config; finalize_json_config(is_wipeout=True)"
        )

        json_line_num = 1
        for idx, l in enumerate(vim.current.buffer, 1):
            trimmed = l.strip()
            if trimmed and not trimmed.startswith("#"):
                json_line_num = idx
                break
        vim.current.window.cursor = (json_line_num, 0)
        vim.command("normal! zt")
        vim.command("redraw")
    except Exception as e:
        util.display_message(f"Error opening JSON editor: {e}", error=True)


def validate_config_json_content(key, content):
    try:
        parsed = json.loads(content)
    except Exception as err:
        return None, f"JSON syntax error: {err}"

    if key.endswith("-command"):
        if isinstance(parsed, str):
            cmd_str = parsed.strip()
            if not cmd_str:
                return None, "Command cannot be empty."
            parsed = {"command": cmd_str, "description": ""}
        elif not isinstance(parsed, (dict, list)):
            return (
                None,
                "Command configuration must be a JSON object (or list of alternative commands).",
            )

        if isinstance(parsed, dict):
            if "alternatives" in parsed:
                if (
                    not isinstance(parsed["alternatives"], list)
                    or not parsed["alternatives"]
                ):
                    return None, "'alternatives' must be a non-empty list of commands."
            elif "command" in parsed:
                cmd_str = str(parsed.get("command", "")).strip()
                if not cmd_str:
                    return None, "Command object must specify a non-empty 'command'."
                desc_str = str(parsed.get("description", "")).strip()
                if not desc_str:
                    return (
                        None,
                        "Command object must specify a non-empty 'description'.",
                    )
                if "options" in parsed:
                    if not isinstance(parsed["options"], list):
                        return None, "'options' must be a list of option objects."
            else:
                return (
                    None,
                    "Command object must contain either 'command' or 'alternatives'.",
                )

    return parsed, None


def finalize_json_config(is_wipeout=True):
    global _VIMINI_PENDING_PROJECT_CONFIG
    global _JSON_EDITOR_STATE
    try:
        buf = vim.current.buffer
        key = ""
        tmp_filename = ""
        config_buf_nr = 0
        if hasattr(buf, "vars"):
            try:
                key = _to_str(buf.vars.get("vimini_config_key"))
                tmp_filename = _to_str(buf.vars.get("vimini_config_tmp_file"))
                config_buf_nr = int(buf.vars.get("vimini_config_buf_nr", 0))
            except Exception:
                pass
        key = key or _JSON_EDITOR_STATE.get("key", "")
        tmp_filename = tmp_filename or _JSON_EDITOR_STATE.get("tmp_filename", "")
        config_buf_nr = config_buf_nr or _JSON_EDITOR_STATE.get("config_buf_nr", 0)
        saved_line = _JSON_EDITOR_STATE.get("config_line_num", 1)
        saved_col = _JSON_EDITOR_STATE.get("config_col", 1)
        if not key or not tmp_filename or not os.path.exists(tmp_filename):
            return

        with open(tmp_filename, "r", encoding="utf-8") as f:
            raw_content = f.read()

        initial_content = _JSON_EDITOR_STATE.get("initial_content")
        if (
            initial_content is not None
            and raw_content.strip() == initial_content.strip()
        ):
            if is_wipeout:
                try:
                    os.remove(tmp_filename)
                except Exception:
                    pass
                _JSON_EDITOR_STATE["last_error_content"] = None
            return

        last_error_content = _JSON_EDITOR_STATE.get("last_error_content")
        if (
            last_error_content is not None
            and raw_content.strip() == last_error_content.strip()
        ):
            if is_wipeout:
                try:
                    os.remove(tmp_filename)
                except Exception:
                    pass
                _JSON_EDITOR_STATE["last_error_content"] = None
                util.display_message("Configuration changes abandoned.", history=True)
            return

        clean_lines = [
            line
            for line in raw_content.splitlines(keepends=True)
            if not line.strip().startswith("#")
        ]
        content = "".join(clean_lines).strip()

        if not content:
            if is_wipeout:
                try:
                    os.remove(tmp_filename)
                except Exception:
                    pass
                _JSON_EDITOR_STATE["last_error_content"] = None
            return

        parsed, err_msg = validate_config_json_content(key, content)
        if err_msg is not None:
            if not is_wipeout:
                util.display_message(f"Configuration error: {err_msg}", error=True)
                return

            error_marker = "# === CONFIGURATION VALIDATION ERROR ==="
            if error_marker in raw_content:
                base_raw = raw_content[: raw_content.index(error_marker)].rstrip()
            else:
                base_raw = raw_content.rstrip()

            error_comment_block = (
                f"\n\n{error_marker}\n"
                f"# Error: {err_msg}\n"
                "#\n"
                "# To fix: edit the configuration above, save (:w) and quit (:q).\n"
                "# To abandon: quit without making any changes (:q or :q!).\n"
                "# ======================================\n"
            )
            reopen_content = base_raw + error_comment_block
            with open(tmp_filename, "w", encoding="utf-8") as f:
                f.write(reopen_content)

            _JSON_EDITOR_STATE["last_error_content"] = reopen_content
            _JSON_EDITOR_STATE["key"] = key
            _JSON_EDITOR_STATE["tmp_filename"] = tmp_filename
            _JSON_EDITOR_STATE["config_buf_nr"] = config_buf_nr
            _JSON_EDITOR_STATE["config_line_num"] = saved_line
            _JSON_EDITOR_STATE["config_col"] = saved_col

            vim.command(
                "call timer_start(50, { -> execute('py3 from vimini.config import reopen_json_editor; reopen_json_editor()') })"
            )
            return

        _VIMINI_PENDING_PROJECT_CONFIG[key] = parsed
        if is_wipeout:
            try:
                os.remove(tmp_filename)
            except Exception:
                pass
            _JSON_EDITOR_STATE["last_error_content"] = None

        util.display_message(f"Updated configuration for '{key}'.", history=True)
        _refresh_config_buffer(line_num=saved_line, col=saved_col, buf_nr=config_buf_nr)
    except Exception as e:
        util.display_message(f"Error saving JSON configuration: {e}", error=True)


def reopen_json_editor():
    global _JSON_EDITOR_STATE
    try:
        key = _JSON_EDITOR_STATE.get("key", "")
        tmp_filename = _JSON_EDITOR_STATE.get("tmp_filename", "")
        config_buf_nr = _JSON_EDITOR_STATE.get("config_buf_nr", 0)
        saved_line = _JSON_EDITOR_STATE.get("config_line_num", 1)
        saved_col = _JSON_EDITOR_STATE.get("config_col", 1)
        if not key or not tmp_filename or not os.path.exists(tmp_filename):
            return

        util.new_split("horizontal")
        vim.command(f"silent edit {tmp_filename.replace(' ', '\\\\ ')}")
        json_buf = vim.current.buffer
        json_buf.options["filetype"] = "markdown"
        json_buf.options["bufhidden"] = "wipe"
        json_buf.vars["vimini_config_key"] = key
        json_buf.vars["vimini_config_tmp_file"] = tmp_filename
        json_buf.vars["vimini_config_buf_nr"] = int(config_buf_nr)
        title.update_title(json_buf)
        vim.command("syntax match Comment '^\\s*#.*$'")
        vim.command(
            "autocmd BufWritePost <buffer> py3 from vimini.config import finalize_json_config; finalize_json_config(is_wipeout=False)"
        )
        vim.command(
            "autocmd BufWipeout <buffer> py3 from vimini.config import finalize_json_config; finalize_json_config(is_wipeout=True)"
        )

        json_line_num = 1
        for idx, l in enumerate(vim.current.buffer, 1):
            trimmed = l.strip()
            if trimmed and not trimmed.startswith("#"):
                json_line_num = idx
                break
        vim.current.window.cursor = (json_line_num, 0)
        vim.command("normal! zt")
        vim.command("redraw")
    except Exception as e:
        util.display_message(f"Error reopening JSON editor: {e}", error=True)


def clear_config_option():
    global _VIMINI_PENDING_PROJECT_CONFIG
    try:
        buf = vim.current.buffer
        win = vim.current.window
        line_num, col = win.cursor
        key = _find_key_at_or_above(buf, line_num)

        if not key:
            util.display_message("No configuration option selected on this line.")
            return

        _VIMINI_PENDING_PROJECT_CONFIG[key] = None
        _refresh_config_buffer(win, line_num, col)
        util.display_message(f"Cleared '{key}'.")

    except Exception as e:
        util.display_message(f"Error clearing configuration option: {e}", error=True)


def reset_config_options():
    global _VIMINI_PENDING_PROJECT_CONFIG, _VIMINI_ORIGINAL_PROJECT_CONFIG
    try:
        if _VIMINI_ORIGINAL_PROJECT_CONFIG is None:
            return
        _VIMINI_PENDING_PROJECT_CONFIG = dict(_VIMINI_ORIGINAL_PROJECT_CONFIG)
        win = vim.current.window
        line_num, col = win.cursor
        _refresh_config_buffer(win, line_num, col)
        util.display_message("Reset configuration options to last saved state.")
    except Exception as e:
        util.display_message(f"Error resetting configuration options: {e}", error=True)


def reset_global_config_options():
    global _VIMINI_PENDING_GLOBAL_CONFIG
    try:
        if _VIMINI_ORIGINAL_GLOBAL_CONFIG is None:
            return
        _VIMINI_PENDING_GLOBAL_CONFIG = copy.deepcopy(_VIMINI_ORIGINAL_GLOBAL_CONFIG)
        win = vim.current.window
        line_num, col = win.cursor
        _refresh_global_config_buffer(win, line_num, col)
        util.display_message("Reset global configuration to last saved state.")
    except Exception as e:
        util.display_message(f"Error resetting global configuration: {e}", error=True)


def _apply_saved_global_config_runtime(config_data):
    try:
        from vimini import main

        backends = config_data.get("backends", {})
        backend_name = getattr(util, "_BACKEND", None)
        if not backend_name or backend_name not in backends:
            backend_name = get_default_backend(config_data)
        if backend_name and backend_name in backends:
            main.apply_backend_config(config_data, backend_name)
        util.setup_highlights(config_data)
        title.configure_from_global_config(config_data)
    except Exception as e:
        util.log_info(f"Failed to apply saved global config at runtime: {e}")


def confirm_global_config():
    global _VIMINI_PENDING_GLOBAL_CONFIG, _VIMINI_ORIGINAL_GLOBAL_CONFIG
    global _VIMINI_GLOBAL_CONFIG_PATH, _GLOBAL_CONFIG_LINE_MAP
    try:
        if (
            _VIMINI_PENDING_GLOBAL_CONFIG is None
            or _VIMINI_ORIGINAL_GLOBAL_CONFIG is None
        ):
            return
        if _VIMINI_PENDING_GLOBAL_CONFIG == _VIMINI_ORIGINAL_GLOBAL_CONFIG:
            return

        try:
            validate_global_config(_VIMINI_PENDING_GLOBAL_CONFIG)
        except Exception as e:
            util.display_message(f"Global configuration is invalid: {e}", error=True)
            return

        popup_content = [
            "Save global configuration changes?",
            "",
            "---",
            "Accept changes? [y/n]",
        ]
        confirmed = False
        try:
            answer = util.prompt_popup_choice(
                popup_content, title=" Confirm Configuration ", valid_keys=("y", "n")
            )
            confirmed = answer == "y"
        except Exception as e:
            util.log_info(f"Popup creation failed: {e}")
            confirmed = False

        if confirmed:
            if save_global_config(
                _VIMINI_PENDING_GLOBAL_CONFIG, config_path=_VIMINI_GLOBAL_CONFIG_PATH
            ):
                set_global_config(copy.deepcopy(_VIMINI_PENDING_GLOBAL_CONFIG))
                _apply_saved_global_config_runtime(_VIMINI_PENDING_GLOBAL_CONFIG)
                util.display_message(
                    "Global configuration updated and saved.", history=True
                )
            else:
                util.display_message("Failed to save global configuration.", error=True)
        else:
            util.display_message(
                "Global configuration changes discarded.", history=True
            )
    except Exception as e:
        util.display_message(f"Error confirming global configuration: {e}", error=True)
    finally:
        _VIMINI_PENDING_GLOBAL_CONFIG = None
        _VIMINI_ORIGINAL_GLOBAL_CONFIG = None
        _VIMINI_GLOBAL_CONFIG_PATH = None
        _GLOBAL_CONFIG_LINE_MAP = {}


def _refresh_config_buffer(win=None, line_num=None, col=None, buf_nr=None):
    target_buf = None
    if buf_nr:
        try:
            target_buf_nr = int(buf_nr)
            for b in vim.buffers:
                if b.number == target_buf_nr:
                    target_buf = b
                    break
        except Exception:
            pass

    if target_buf is None and win is not None:
        try:
            target_buf = win.buffer
        except Exception:
            pass

    if target_buf is None:
        for b in vim.buffers:
            if b.name and os.path.basename(b.name) == "ViminiProjectConfig":
                target_buf = b
                break

    if target_buf is None:
        target_buf = vim.current.buffer

    project_root = _VIMINI_CONFIG_PROJECT_ROOT
    if not project_root and target_buf is not None and hasattr(target_buf, "vars"):
        try:
            project_root = _to_str(target_buf.vars.get("vimini_config_root"))
        except Exception:
            pass

    project_name = _VIMINI_CONFIG_PROJECT_NAME
    if not project_name and target_buf is not None and hasattr(target_buf, "vars"):
        try:
            project_name = _to_str(target_buf.vars.get("vimini_config_name"))
        except Exception:
            pass

    try:
        data = load_project_data(start_dir=project_root)
    except Exception:
        data = create_default_project_data()
    buffer_lines = _draw_config_listing(
        project_name, project_root, _VIMINI_PENDING_PROJECT_CONFIG, data
    )

    target_buf.options["readonly"] = False
    target_buf.options["modifiable"] = True
    try:
        target_buf[:] = buffer_lines
    finally:
        target_buf.options["modifiable"] = False
        target_buf.options["readonly"] = True

    for w in vim.windows:
        if w.buffer.number == target_buf.number:
            try:
                w.options["wrap"] = True
            except Exception:
                pass
            if line_num is not None and col is not None:
                try:
                    w.cursor = (min(line_num, len(buffer_lines)), col)
                except vim.error:
                    pass

    vim.command("redraw")


def confirm_project_config():
    global _VIMINI_PENDING_PROJECT_CONFIG, _VIMINI_ORIGINAL_PROJECT_CONFIG
    global _VIMINI_CONFIG_PROJECT_ROOT, _VIMINI_CONFIG_PROJECT_NAME
    try:
        if (
            _VIMINI_PENDING_PROJECT_CONFIG is None
            or _VIMINI_ORIGINAL_PROJECT_CONFIG is None
        ):
            return

        if _VIMINI_PENDING_PROJECT_CONFIG == _VIMINI_ORIGINAL_PROJECT_CONFIG:
            return

        project_root = (
            _VIMINI_CONFIG_PROJECT_ROOT or util.get_git_repo_root() or os.getcwd()
        )

        popup_content = ["Save project configuration changes?", ""]
        for k, v in _VIMINI_PENDING_PROJECT_CONFIG.items():
            orig_v = _VIMINI_ORIGINAL_PROJECT_CONFIG.get(k)
            if orig_v != v:
                orig_disp = (
                    json.dumps(orig_v)
                    if isinstance(orig_v, (dict, list))
                    else (orig_v if orig_v is not None else "(not set)")
                )
                new_disp = (
                    json.dumps(v)
                    if isinstance(v, (dict, list))
                    else (v if v is not None else "(not set)")
                )
                popup_content.append(f"  {k}: {orig_disp} -> {new_disp}")

        popup_content.extend(["", "---", "Accept changes? [y/n]"])

        confirmed = False
        try:
            answer = util.prompt_popup_choice(
                popup_content, title=" Confirm Configuration ", valid_keys=("y", "n")
            )
            confirmed = answer == "y"
        except (vim.error, ValueError, TypeError):
            pass

        if confirmed:
            try:
                data = load_project_data(start_dir=project_root)
            except Exception:
                data = create_default_project_data()
            data["configuration"] = _VIMINI_PENDING_PROJECT_CONFIG
            if save_project_data(data, start_dir=project_root):
                util.display_message(
                    "Project configuration updated and saved.", history=True
                )
            else:
                util.display_message(
                    "Failed to save project configuration.", error=True
                )
        else:
            util.display_message(
                "Project configuration changes discarded.", history=True
            )

    except Exception as e:
        util.display_message(f"Error confirming project configuration: {e}", error=True)
    finally:
        _VIMINI_PENDING_PROJECT_CONFIG = None
        _VIMINI_ORIGINAL_PROJECT_CONFIG = None
        _VIMINI_CONFIG_PROJECT_ROOT = None
        _VIMINI_CONFIG_PROJECT_NAME = None
