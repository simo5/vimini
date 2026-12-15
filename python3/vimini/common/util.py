# Vimini Agent Package
# Common utility module for vimini without vim dependency.
import os
import copy
import threading
import tempfile
import shutil
import contextlib
import json
import subprocess
import re
import logging
import shlex
import difflib

PROJECTS_DIR = os.path.expanduser("~/.var/vimini/projects")
CURRENT_PROJECT_DATA_VERSION = "0.1"
DEFAULT_TEST_TIMEOUT = 60
_MAX_PROJECT_CACHE_ENTRIES = 16

_PROJECT_CACHE_LOCK = threading.Lock()
_PROJECT_DATA_CACHE = {}  # file_path -> (stat_sig, data_dict)
_PROJECT_PATH_CACHE = {}  # (PROJECTS_DIR, norm_start_dir) -> file_path
_LOGGED_INVALID_PROJECT_VALUES = set()  # (scope, key, repr(val))

PROJECT_CONFIG_SCHEMA = {
    "build-command": {
        "label": "Build Command",
        "description": "Command to compile or build the project",
        "default": None,
        "type": "string",
    },
    "build-permission": {
        "label": "Build Permission",
        "description": "Permission for build command (Allow, Deny, or Ask)",
        "default": "Ask",
        "type": "choice",
        "choices": ["Ask", "Allow", "Deny"],
    },
    "test-command": {
        "label": "Test Command",
        "description": "Command to run the project test suite",
        "default": None,
        "type": "string",
    },
    "test-permission": {
        "label": "Test Permission",
        "description": "Permission for test command (Allow, Deny, or Ask)",
        "default": "Ask",
        "type": "choice",
        "choices": ["Ask", "Allow", "Deny"],
    },
    "test-timeout": {
        "label": "Test Timeout",
        "description": (
            "Maximum timeout in seconds for test execution (default 60, range 1-3600)"
        ),
        "default": DEFAULT_TEST_TIMEOUT,
        "type": "integer",
        "min": 1,
        "max": 3600,
    },
    "review-max-turns": {
        "label": "Review Max Turns",
        "description": (
            "Maximum tool iterations for review agents (default fallback to global setting, range 1-200)"
        ),
        "default": None,
        "type": "integer",
        "min": 1,
        "max": 200,
    },
    "format-command": {
        "label": "Format Command",
        "description": "Command to format project code",
        "default": None,
        "type": "string",
    },
    "format-permission": {
        "label": "Format Permission",
        "description": "Permission for format command (Allow, Deny, or Ask)",
        "default": "Allow",
        "type": "choice",
        "choices": ["Ask", "Allow", "Deny"],
    },
    "compilation-needed": {
        "label": "Compilation Needed",
        "description": "Whether compilation is required (true/false, default false)",
        "default": False,
        "type": "boolean",
    },
    "worktree": {
        "label": "Worktree Directory",
        "description": "Directory for temporary worktrees (e.g. ~/.var/vimini/worktree)",
        "default": None,
        "type": "string",
    },
    "commit-trailer": {
        "label": "Commit Trailer Format",
        "description": "Format for commit trailer (default 'Assisted-by: {model}')",
        "default": "Assisted-by: {model}",
        "type": "string",
    },
    "commit-permission": {
        "label": "Commit Permission",
        "description": "Permission for chat commits (User-Only, Ask, Allow, or Deny)",
        "default": "User-Only",
        "type": "choice",
        "choices": ["User-Only", "Ask", "Allow", "Deny"],
    },
    "chat-interaction": {
        "label": "Chat Interaction",
        "description": "Chat interaction mode for ViminiChat (Global Default, Pop-up, or inline)",
        "default": "Global Default",
        "type": "choice",
        "choices": ["Global Default", "Pop-up", "inline"],
    },
    "chat-notification": {
        "label": "Chat Notification",
        "description": "Notification when ViminiChat requires user action (Global Default, Off, Terminal Bell, or aplay)",
        "default": "Global Default",
        "type": "choice",
        "choices": ["Global Default", "Off", "Terminal Bell", "aplay"],
    },
    "web-fetch-permission": {
        "label": "Web Fetch Permission",
        "description": "Permission for agent web queries via fetch_url (Disabled, Ask, or Allow)",
        "default": "Disabled",
        "type": "choice",
        "choices": ["Disabled", "Ask", "Allow"],
    },
    "web-fetch-allowed-domains": {
        "label": "Web Fetch Allowed Domains",
        "description": "Optional comma-separated or JSON list of allowed domains/wildcards (e.g. docs.python.org, *.readthedocs.io)",
        "default": None,
        "type": "string",
    },
}


def get_git_repo_root(start_dir=None):
    """
    Finds the root directory of the git repository starting from start_dir or current working directory.
    Does not require vim.
    """
    if start_dir is None:
        start_dir = os.getcwd()
    try:
        res = subprocess.run(
            ["git", "-C", start_dir, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return os.path.realpath(res.stdout.strip())
    except Exception:
        pass
    return None


def get_project_root(start_dir=None):
    """
    Returns the repository root path if inside a git repo, otherwise the absolute path of start_dir or cwd.
    """
    if start_dir is None:
        start_dir = os.getcwd()
    repo_root = get_git_repo_root(start_dir)
    if repo_root:
        return repo_root
    return os.path.realpath(start_dir)


def get_project_name(start_dir=None):
    """
    Returns the project name based on the git repository directory name or current working directory.
    """
    if start_dir is None:
        start_dir = os.getcwd()
    repo_root = get_git_repo_root(start_dir)
    if repo_root:
        return os.path.basename(repo_root)
    name = os.path.basename(os.path.realpath(start_dir))
    return name if name else "temp"


def get_project_data_file_path(project_name=None, start_dir=None):
    """
    Returns the path to the project data JSON file in ~/.var/vimini/projects.
    """
    if not project_name:
        project_name = get_project_name(start_dir)
    if not project_name or project_name == "temp":
        return None
    return os.path.join(PROJECTS_DIR, project_name)


def _get_file_stat_sig(file_path):
    try:
        st = os.stat(file_path)
        return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _resolve_project_data_file_path(project_name=None, start_dir=None):
    if project_name:
        return get_project_data_file_path(project_name, start_dir)
    norm_dir = os.path.realpath(start_dir or os.getcwd())
    cache_key = (PROJECTS_DIR, norm_dir)
    with _PROJECT_CACHE_LOCK:
        if cache_key in _PROJECT_PATH_CACHE:
            return _PROJECT_PATH_CACHE[cache_key]
    file_path = get_project_data_file_path(None, norm_dir)
    with _PROJECT_CACHE_LOCK:
        if len(_PROJECT_PATH_CACHE) >= _MAX_PROJECT_CACHE_ENTRIES:
            _PROJECT_PATH_CACHE.pop(next(iter(_PROJECT_PATH_CACHE)))
        _PROJECT_PATH_CACHE[cache_key] = file_path
    return file_path


def get_project_cache_stats():
    """
    Returns lightweight counts of the in-memory project configuration caches.
    """
    with _PROJECT_CACHE_LOCK:
        return {
            "data_cache_entries": len(_PROJECT_DATA_CACHE),
            "path_cache_entries": len(_PROJECT_PATH_CACHE),
            "max_entries": _MAX_PROJECT_CACHE_ENTRIES,
        }


def invalidate_project_data_cache(file_path=None):
    """
    Invalidates cached project configuration data (and any deduplicated
    invalid-value diagnostics) for a specific file_path, or all cached
    projects when file_path is None.
    """
    with _PROJECT_CACHE_LOCK:
        if file_path is None:
            _PROJECT_DATA_CACHE.clear()
            _PROJECT_PATH_CACHE.clear()
            _LOGGED_INVALID_PROJECT_VALUES.clear()
        else:
            _PROJECT_DATA_CACHE.pop(file_path, None)
            stale = {
                entry
                for entry in _LOGGED_INVALID_PROJECT_VALUES
                if entry[0] == file_path
            }
            _LOGGED_INVALID_PROJECT_VALUES.difference_update(stale)


def _log_invalid_project_choice_once(scope, key, val, choices, fallback):
    warn_key = (scope or "", key, repr(val))
    with _PROJECT_CACHE_LOCK:
        if warn_key in _LOGGED_INVALID_PROJECT_VALUES:
            return
        _LOGGED_INVALID_PROJECT_VALUES.add(warn_key)
    allowed = ", ".join(str(c) for c in choices)
    logging.getLogger("vimini").info(
        "Invalid project configuration '%s' value %r (expected one of: %s); falling back to '%s'.",
        key,
        val,
        allowed,
        fallback,
    )


def get_commit_permission(start_dir=None):
    """
    Returns normalized commit-permission: 'user-only', 'ask', 'allow', or 'deny'.
    Defaults safely to 'user-only' if unset or invalid (fail-closed).
    """
    val = get_project_config(
        "commit-permission", start_dir=start_dir, default="User-Only"
    )
    val_str = str(val).strip().lower() if val else "user-only"
    if val_str in ("allow", "ask", "deny", "user-only"):
        return val_str
    return "user-only"


def get_web_fetch_permission(start_dir=None):
    """
    Returns normalized web-fetch-permission: 'disabled', 'ask', or 'allow'.
    Defaults safely to 'disabled' if unset or invalid (fail-closed).
    """
    val = get_project_config(
        "web-fetch-permission", start_dir=start_dir, default="Disabled"
    )
    val_str = str(val).strip().lower() if val else "disabled"
    if val_str in ("disabled", "ask", "allow"):
        return val_str
    return "disabled"


def get_web_fetch_allowed_domains(start_dir=None):
    """
    Returns the configured per-project web-fetch-allowed-domains value
    (string or list of domain patterns), or None if unset.
    """
    return get_project_config(
        "web-fetch-allowed-domains", start_dir=start_dir, default=None
    )


def create_default_project_data():
    """
    Returns a new default project data dictionary.
    """
    config = {k: v.get("default") for k, v in PROJECT_CONFIG_SCHEMA.items()}
    return {
        "version": CURRENT_PROJECT_DATA_VERSION,
        "configuration": config,
        "files": [],
    }


def _parse_version(v):
    if not isinstance(v, str):
        return (0,)
    try:
        return tuple(int(x) for x in v.strip().split("."))
    except Exception:
        return (0,)


def upgrade_project_data(raw_data):
    """
    Upgrades project data to the current format ("0.1").
    Migrates legacy list-based context file lists to the 'files' section.
    If raw_data is a dict with a version higher than CURRENT_PROJECT_DATA_VERSION,
    raises a ValueError.
    """
    default = create_default_project_data()
    if isinstance(raw_data, list):
        default["files"] = raw_data
        return default
    elif isinstance(raw_data, dict):
        version = raw_data.get("version", CURRENT_PROJECT_DATA_VERSION)
        if _parse_version(version) > _parse_version(CURRENT_PROJECT_DATA_VERSION):
            raise ValueError(
                f"Project configuration version '{version}' is higher than supported version '{CURRENT_PROJECT_DATA_VERSION}'."
            )

        config = raw_data.get("configuration", {})
        if not isinstance(config, dict):
            config = {}
        for k, schema_item in PROJECT_CONFIG_SCHEMA.items():
            if k not in config:
                config[k] = schema_item.get("default")
        # Normalize single-string commands to dict with description
        for cmd_key in ("build-command", "test-command", "format-command"):
            cmd_val = config.get(cmd_key)
            if isinstance(cmd_val, str) and cmd_val.strip():
                if cmd_val.strip().startswith("{"):
                    try:
                        p = json.loads(cmd_val)
                        if isinstance(p, dict):
                            if "description" not in p:
                                p["description"] = ""
                            config[cmd_key] = p
                            continue
                    except Exception:
                        pass
                config[cmd_key] = {"command": cmd_val.strip(), "description": ""}
        files = raw_data.get("files", [])
        if not isinstance(files, list):
            files = []
        return {
            "version": CURRENT_PROJECT_DATA_VERSION,
            "configuration": config,
            "files": files,
        }
    raise ValueError(
        f"Invalid project configuration format: expected dict or list, got {type(raw_data).__name__}"
    )


def load_project_data(project_name=None, start_dir=None):
    file_path = _resolve_project_data_file_path(project_name, start_dir)
    if not file_path:
        return create_default_project_data()
    stat_sig = _get_file_stat_sig(file_path)
    if stat_sig is None:
        invalidate_project_data_cache(file_path)
        return create_default_project_data()

    with _PROJECT_CACHE_LOCK:
        cached = _PROJECT_DATA_CACHE.get(file_path)
        if cached is not None and cached[0] == stat_sig:
            return copy.deepcopy(cached[1])
    if cached is not None:
        invalidate_project_data_cache(file_path)

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            raw_data = json.load(f)
        data = upgrade_project_data(raw_data)
        # Save if format was upgraded
        if isinstance(raw_data, list) or (
            isinstance(raw_data, dict)
            and raw_data.get("version") != CURRENT_PROJECT_DATA_VERSION
        ):
            save_project_data(data, project_name, start_dir)
            stat_sig = _get_file_stat_sig(file_path)
        if stat_sig is not None:
            with _PROJECT_CACHE_LOCK:
                if len(_PROJECT_DATA_CACHE) >= _MAX_PROJECT_CACHE_ENTRIES:
                    _PROJECT_DATA_CACHE.pop(next(iter(_PROJECT_DATA_CACHE)))
                _PROJECT_DATA_CACHE[file_path] = (stat_sig, copy.deepcopy(data))
        return data
    except Exception:
        invalidate_project_data_cache(file_path)
        raise


def save_project_data(data, project_name=None, start_dir=None):
    file_path = _resolve_project_data_file_path(project_name, start_dir)
    if not file_path:
        return False
    invalidate_project_data_cache(file_path)
    temp_target = f"{file_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(temp_target, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(temp_target, file_path)
        return True
    except Exception:
        return False
    finally:
        if os.path.exists(temp_target):
            try:
                os.remove(temp_target)
            except OSError:
                pass


def get_project_config(key, project_name=None, start_dir=None, default=None):
    try:
        data = load_project_data(project_name, start_dir)
    except Exception:
        return default
    config = data.get("configuration", {})
    if isinstance(config, dict):
        val = config.get(key)
        if val is None:
            schema_default = PROJECT_CONFIG_SCHEMA.get(key, {}).get("default")
            if schema_default is not None:
                val = schema_default
            elif key.endswith("-permission"):
                val = "Ask"
            else:
                val = default

        schema_info = PROJECT_CONFIG_SCHEMA.get(key, {})
        schema_type = schema_info.get("type")
        if schema_type == "boolean" and val is not None:
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                return val.strip().lower() in ("true", "1", "yes", "on")
            return bool(val)
        if schema_type == "choice" and val is not None:
            choices = schema_info.get("choices", [])
            choice_map = {str(c).strip().lower(): c for c in choices}
            cleaned = str(val).strip().lower()
            if cleaned in choice_map:
                return choice_map[cleaned]
            fallback = schema_info.get("default", default)
            scope = _resolve_project_data_file_path(project_name, start_dir)
            _log_invalid_project_choice_once(scope, key, val, choices, fallback)
            return fallback
        if schema_type == "integer" and val is not None:
            if isinstance(val, bool):
                return schema_info.get("default", default)
            try:
                parsed_float = float(val)
                parsed_int = (
                    int(parsed_float)
                    if parsed_float.is_integer()
                    else int(round(parsed_float))
                )
            except (TypeError, ValueError, OverflowError):
                return schema_info.get("default", default)

            # Bounds are declared by the schema, so each integer option defines
            # its own range instead of inheriting test-timeout semantics. Any
            # out-of-range value is clamped to the nearest declared bound.
            min_val = schema_info.get("min")
            if min_val is not None and parsed_int < min_val:
                logging.getLogger("vimini").warning(
                    "Configuration '%s' value %s is below minimum %s; clamping to %s.",
                    key,
                    val,
                    min_val,
                    min_val,
                )
                return min_val

            max_val = schema_info.get("max")
            if max_val is not None and parsed_int > max_val:
                logging.getLogger("vimini").warning(
                    "Configuration '%s' value %s exceeds maximum %s; clamping to %s.",
                    key,
                    val,
                    max_val,
                    max_val,
                )
                return max_val

            return parsed_int
        return val
    return default


def set_project_config(key, value, project_name=None, start_dir=None):
    data = load_project_data(project_name, start_dir)
    data["configuration"][key] = value
    return save_project_data(data, project_name, start_dir)


def parse_tool_command_config(raw_config):
    """
    Parses raw configuration for build, test, or format commands into a normalized structure.
    Supports:
    - Simple command string (e.g. "cargo build")
    - Alternative commands list (e.g. ["make debug", "make release"] or list of dicts)
    - Dict specifying alternatives: {"alternatives": [...]}
    - Dict specifying base command and options/arguments:
      {
        "command": "pytest",
        "description": "Run pytest suite",
        "options": [
          {"name": "verbose", "flag": "-v", "type": "option", "has_value": false, "description": "Verbose output"},
          {"name": "keyword", "flag": "-k", "type": "option", "has_value": true, "description": "Keyword filter"},
          {"name": "mode", "flag": "--mode", "type": "option", "choices": ["fast", "slow"], "description": "Speed mode"},
          {"name": "test_path", "type": "argument", "description": "Target test file"}
        ]
      }
    """
    if raw_config is None:
        return None

    if isinstance(raw_config, str):
        stripped = raw_config.strip()
        if not stripped:
            return None
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
                return parse_tool_command_config(parsed)
            except Exception:
                pass
        return {
            "type": "simple",
            "command": stripped,
            "description": f"Shell command: {stripped}",
        }

    if isinstance(raw_config, list):
        alts = []
        for item in raw_config:
            if isinstance(item, str):
                cmd = item.strip()
                alts.append(
                    {"command": cmd, "name": cmd, "description": f"Execute: {cmd}"}
                )
            elif isinstance(item, dict):
                cmd = str(item.get("command", "")).strip()
                name = str(item.get("name", cmd)).strip()
                desc = str(item.get("description", f"Execute: {cmd}")).strip()
                alts.append({"command": cmd, "name": name, "description": desc})
        return {
            "type": "alternatives",
            "description": "Select one of the configured alternative commands (all-or-nothing)",
            "alternatives": alts,
        }

    if isinstance(raw_config, dict):
        if "alternatives" in raw_config and isinstance(
            raw_config["alternatives"], list
        ):
            alts = []
            for item in raw_config["alternatives"]:
                if isinstance(item, str):
                    cmd = item.strip()
                    alts.append(
                        {"command": cmd, "name": cmd, "description": f"Execute: {cmd}"}
                    )
                elif isinstance(item, dict):
                    cmd = str(item.get("command", "")).strip()
                    name = str(item.get("name", cmd)).strip()
                    desc = str(item.get("description", f"Execute: {cmd}")).strip()
                    alts.append({"command": cmd, "name": name, "description": desc})
            return {
                "type": "alternatives",
                "description": str(
                    raw_config.get(
                        "description",
                        "Select one of the configured alternative commands (all-or-nothing)",
                    )
                ),
                "alternatives": alts,
            }

        base_cmd = str(raw_config.get("command", "")).strip()
        desc = str(raw_config.get("description", ""))
        raw_items = []
        if "options" in raw_config and isinstance(raw_config["options"], list):
            raw_items.extend(raw_config["options"])
        if "arguments" in raw_config and isinstance(raw_config["arguments"], list):
            for a in raw_config["arguments"]:
                if isinstance(a, dict) and "type" not in a:
                    a = dict(a)
                    a["type"] = "argument"
                raw_items.append(a)

        normalized_items = []
        for idx, item in enumerate(raw_items):
            if isinstance(item, str):
                if item.startswith("-"):
                    item_name = item.lstrip("-").replace("-", "_")
                    item = {
                        "name": item_name,
                        "flag": item,
                        "type": "option",
                        "has_value": False,
                    }
                else:
                    item = {"name": item.replace("-", "_"), "type": "argument"}
            if not isinstance(item, dict):
                continue

            opt_type = item.get("type")
            flag = item.get("flag")
            if not opt_type:
                opt_type = "option" if flag else "argument"

            name = item.get("name")
            if not name:
                if flag:
                    name = flag.lstrip("-").replace("-", "_")
                else:
                    name = f"arg_{idx + 1}"

            clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
            if clean_name and clean_name[0].isdigit():
                clean_name = f"arg_{clean_name}"
            if not clean_name:
                clean_name = f"opt_{idx + 1}"

            choices = item.get("choices")
            if choices and isinstance(choices, list):
                choices = [str(c) for c in choices]
            else:
                choices = None

            opt_desc = str(item.get("description", ""))

            if opt_type == "option":
                if not flag:
                    flag = f"--{name}"
                has_val = item.get("has_value")
                if has_val is None:
                    has_val = item.get("takes_value")
                if has_val is None:
                    has_val = (
                        True
                        if (choices or item.get("value_type") == "string")
                        else False
                    )

                normalized_items.append(
                    {
                        "name": clean_name,
                        "raw_name": name,
                        "type": "option",
                        "flag": flag,
                        "description": opt_desc,
                        "has_value": bool(has_val),
                        "choices": choices,
                        "required": bool(item.get("required", False)),
                    }
                )
            else:
                normalized_items.append(
                    {
                        "name": clean_name,
                        "raw_name": name,
                        "type": "argument",
                        "description": opt_desc,
                        "choices": choices,
                        "required": bool(item.get("required", False)),
                    }
                )

        return {
            "type": "command_with_options",
            "command": base_cmd,
            "description": desc,
            "options": normalized_items,
        }

    return None


def get_project_tool_config(tool_label, project_name=None, start_dir=None):
    """
    Returns the parsed configuration for tool_label ('build', 'test', or 'format').
    Checks:
    1. {tool_label}-command
    2. {tool_label}-commands
    3. {tool_label}-alternatives
    4. {tool_label}-options
    """
    try:
        data = load_project_data(project_name, start_dir)
    except Exception:
        return None

    config = data.get("configuration", {})
    if not isinstance(config, dict):
        return None

    cmd_val = config.get(f"{tool_label}-command")
    if cmd_val is None:
        cmd_val = config.get(f"{tool_label}-commands")

    alts_val = config.get(f"{tool_label}-alternatives")
    if alts_val is not None:
        if isinstance(alts_val, list):
            return parse_tool_command_config({"alternatives": alts_val})
        elif isinstance(alts_val, dict):
            return parse_tool_command_config(alts_val)

    opts_val = config.get(f"{tool_label}-options")
    if opts_val is not None and isinstance(cmd_val, str):
        return parse_tool_command_config(
            {
                "command": cmd_val,
                "options": opts_val if isinstance(opts_val, list) else [opts_val],
            }
        )

    if cmd_val is not None:
        return parse_tool_command_config(cmd_val)

    return None


def validate_tool_call(tool_label, args_dict, tool_config):
    """
    Validates args_dict against tool_config.
    Returns (is_valid: bool, result_or_error: str).
    If is_valid is True, result_or_error is the composed command string.
    If is_valid is False, result_or_error is the determinable error explanation for the AI.
    """
    if not tool_config:
        return False, f"No {tool_label} command is configured for this project."

    args_dict = args_dict or {}

    # Case 1: Simple command (no options accepted)
    if tool_config["type"] == "simple":
        non_empty = {
            k: v
            for k, v in args_dict.items()
            if v is not None and v is not False and v != ""
        }
        if non_empty:
            return (
                False,
                f"The configured {tool_label} command '{tool_config['command']}' accepts no options or arguments, but received: {list(non_empty.keys())}.",
            )
        return True, tool_config["command"]

    # Case 2: Alternative commands (all-or-nothing, select one)
    if tool_config["type"] == "alternatives":
        allowed_alts = tool_config.get("alternatives", [])
        valid_commands = [alt["command"] for alt in allowed_alts]
        valid_names = [alt["name"] for alt in allowed_alts if alt.get("name")]

        unexpected = [
            k
            for k in args_dict.keys()
            if k not in ("command", "selected_command", "cmd", "name")
        ]
        if unexpected:
            return False, (
                f"Alternative commands are all-or-nothing and do not accept additional options or flags. "
                f"Unexpected parameter(s): {unexpected}. "
                f"Allowed alternative commands: {valid_commands}."
            )

        selected = None
        for k in ("command", "selected_command", "cmd", "name"):
            if k in args_dict and args_dict[k]:
                selected = str(args_dict[k]).strip()
                break

        if not selected:
            return False, (
                f"No command selected. You must select one of the following alternative commands via the 'command' parameter: "
                f"{valid_commands}."
            )

        matched_cmd = None
        for alt in allowed_alts:
            if selected == alt["command"] or (
                alt.get("name") and selected == alt["name"]
            ):
                matched_cmd = alt["command"]
                break

        if not matched_cmd:
            return False, (
                f"'{selected}' is not one of the allowed alternative commands. "
                f"Allowed choices are: {valid_commands}."
            )

        return True, matched_cmd

    # Case 3: Command with options and arguments
    if tool_config["type"] == "command_with_options":
        base_cmd = tool_config.get("command", "")
        configured_items = tool_config.get("options", [])
        name_map = {item["name"]: item for item in configured_items}
        raw_name_map = {
            item["raw_name"]: item for item in configured_items if item.get("raw_name")
        }
        flag_map = {item["flag"]: item for item in configured_items if item.get("flag")}

        errors = []
        unrecognized = []
        processed_args = {}

        # Flatten args_dict in case AI passes nested 'options' or 'arguments'
        flat_args = {}
        for k, v in args_dict.items():
            if k in ("options", "arguments", "args") and isinstance(v, dict):
                flat_args.update(v)
            elif k in ("flags", "options") and isinstance(v, list):
                for f in v:
                    if isinstance(f, str):
                        flat_args[f] = True
            else:
                flat_args[k] = v

        for k, v in flat_args.items():
            item = name_map.get(k) or raw_name_map.get(k) or flag_map.get(k)
            if not item:
                unrecognized.append(k)
                continue
            processed_args[item["name"]] = (item, v)

        if unrecognized:
            allowed_names = sorted(
                list(set(list(name_map.keys()) + list(flag_map.keys())))
            )
            errors.append(
                f"Unrecognized parameter(s): {unrecognized}. Allowed parameters: {allowed_names}."
            )

        # Check required arguments
        for item in configured_items:
            if item.get("required") and item["name"] not in processed_args:
                errors.append(
                    f"Missing required argument '{item['name']}' ({item.get('description', '')})."
                )

        options_to_apply = []
        arguments_to_apply = []

        for item in configured_items:
            name = item["name"]
            if name not in processed_args:
                continue
            _, val = processed_args[name]
            if val is None:
                continue

            if item["type"] == "option":
                flag = item["flag"]
                has_value = item.get("has_value")
                if has_value is None:
                    has_value = bool(item.get("choices") or item.get("takes_value"))
                if not has_value:
                    if isinstance(val, bool):
                        if val:
                            options_to_apply.append((item, None))
                    elif isinstance(val, str) and val.lower() in ("true", "1", "yes"):
                        options_to_apply.append((item, None))
                    elif isinstance(val, str) and val.lower() in (
                        "false",
                        "0",
                        "no",
                        "",
                    ):
                        pass
                    elif val in (1,):
                        options_to_apply.append((item, None))
                    elif val in (0,):
                        pass
                    else:
                        errors.append(
                            f"Option '{name}' (flag '{flag}') takes no value (boolean flag). "
                            f"Expected boolean (true/false), but received: {repr(val)}."
                        )
                else:
                    if isinstance(val, (dict, list)):
                        errors.append(
                            f"Value for option '{name}' must be a single command line argument string, "
                            f"not a {type(val).__name__}."
                        )
                        continue

                    val_str = str(val)
                    if "\n" in val_str or "\r" in val_str:
                        errors.append(
                            f"Value for option '{name}' cannot contain newline characters."
                        )
                        continue

                    choices = item.get("choices")
                    if choices and val_str not in choices:
                        errors.append(
                            f"Invalid value {repr(val_str)} for option '{name}'. "
                            f"Allowed choices are: {choices}."
                        )
                        continue

                    options_to_apply.append((item, val_str))
            else:
                # argument
                if isinstance(val, (dict, list)):
                    errors.append(
                        f"Value for argument '{name}' must be a single command line argument string, "
                        f"not a {type(val).__name__}."
                    )
                    continue

                val_str = str(val)
                if "\n" in val_str or "\r" in val_str:
                    errors.append(
                        f"Value for argument '{name}' cannot contain newline characters."
                    )
                    continue

                choices = item.get("choices")
                if choices and val_str not in choices:
                    errors.append(
                        f"Invalid value {repr(val_str)} for argument '{name}'. "
                        f"Allowed choices are: {choices}."
                    )
                    continue

                arguments_to_apply.append((item, val_str))

        if errors:
            err_msg = "Command rejected due to schema validation errors:\n" + "\n".join(
                f"- {e}" for e in errors
            )
            return False, err_msg

        # Compose command line
        composed_parts = [base_cmd] if base_cmd else []
        for item, val_str in options_to_apply:
            flag = item["flag"]
            if val_str is None:
                composed_parts.append(flag)
            else:
                if flag.endswith("="):
                    composed_parts.append(f"{flag}{shlex.quote(val_str)}")
                else:
                    composed_parts.append(f"{flag} {shlex.quote(val_str)}")

        for item, val_str in arguments_to_apply:
            composed_parts.append(shlex.quote(val_str))

        composed_cmd = " ".join(composed_parts).strip()
        return True, composed_cmd

    return False, f"Unknown configuration type for {tool_label} command."


def get_relative_path(file_path, repo_name=None, git_root=None):
    """
    Computes a path for a file relative to its git repository root,
    or to the user's home directory as a fallback.
    Prepends the capitalized git repo name or 'HOME' to the path.
    """
    if not file_path:
        return ""

    abs_path = os.path.realpath(file_path)

    if git_root and abs_path.startswith(git_root):
        relative_path = os.path.relpath(abs_path, git_root)
        if not repo_name:
            repo_name = os.path.basename(git_root)
        if repo_name:
            return f"{repo_name.upper()}:{relative_path}"
        return relative_path

    home_dir = os.path.expanduser("~")
    # Check if the path is inside the home directory.
    if abs_path.startswith(home_dir):
        try:
            relative_path = os.path.relpath(abs_path, home_dir)
            return f"HOME:{relative_path}"
        except ValueError:
            # This can happen on Windows if home_dir and abs_path are on different drives,
            # even with startswith check if symlinks are involved. Fallback is safe.
            pass

    # Fallback for files not in git repo or home, or on different drives on Windows.
    return os.path.basename(abs_path)


def list_directory(directory_path=".", project_root=None):
    try:
        if not project_root:
            project_root = get_project_root()
        else:
            project_root = os.path.realpath(project_root)
        target_path = os.path.realpath(os.path.join(project_root, directory_path))

        try:
            if os.path.commonpath([project_root, target_path]) != project_root:
                return "Security error: Cannot list directories above the project directory."
        except ValueError:
            return "Security error: Path resolution failed or invalid cross-drive path."

        if not os.path.exists(target_path):
            return f"Error: Directory '{directory_path}' does not exist."
        if not os.path.isdir(target_path):
            return f"Error: Path '{directory_path}' is not a directory."

        entries = os.listdir(target_path)
        res = []
        for entry in sorted(entries):
            full = os.path.join(target_path, entry)
            if os.path.isdir(full):
                res.append(f"{entry}/")
            else:
                res.append(entry)
        return "\n".join(res)
    except Exception as e:
        return f"Error listing directory: {e}"


def read_file(filepath, project_root=None):
    try:
        if not project_root:
            project_root = get_project_root()
        else:
            project_root = os.path.realpath(project_root)
        target_path = os.path.realpath(os.path.join(project_root, filepath))

        try:
            if os.path.commonpath([project_root, target_path]) != project_root:
                return "Security error: Cannot read files above the project directory."
        except ValueError:
            return "Security error: Path resolution failed or invalid cross-drive path."

        if not os.path.exists(target_path):
            return f"Error: File '{filepath}' does not exist."
        if not os.path.isfile(target_path):
            return f"Error: Path '{filepath}' is not a regular file."

        with open(target_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception as e:
        return f"Error reading file: {e}"


def list_git_commits(project_root=None, max_count=10, revision="HEAD", file_path=None):
    """
    Lists recent git commits in the repository.
    Returns formatted string with commit hashes, authors, dates, and subjects.
    """
    repo_path = get_git_repo_root(project_root)
    if not repo_path:
        return "Error: Not inside a git repository."

    try:
        max_count = int(max_count)
        if max_count < 1:
            max_count = 10
        elif max_count > 50:
            max_count = 50
    except (ValueError, TypeError):
        max_count = 10

    if revision is None or str(revision).strip() == "":
        revision = "HEAD"
    else:
        revision = str(revision).strip()

    if revision.startswith("-"):
        return "Security error: Git options starting with '-' are not allowed."

    if not re.match(r"^[a-zA-Z0-9_\-\./\^~@{}]+$", revision):
        return f"Security error: Invalid revision '{revision}'."

    cmd = [
        "git",
        "-C",
        repo_path,
        "log",
        f"-n{max_count}",
        "--pretty=format:%h | %an | %ad | %s",
        "--date=short",
        revision,
    ]

    if file_path:
        file_path_str = str(file_path).strip()
        if file_path_str.startswith("-"):
            return "Security error: File paths starting with '-' are not allowed."
        cmd.extend(["--", file_path_str])

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode != 0:
            err = (res.stderr or "git log failed.").strip()
            return f"Error listing git commits: {err}"
        out = res.stdout.strip()
        if not out:
            return "No commits found."
        return out
    except Exception as e:
        return f"Error executing git log: {e}"


def get_git_commit(
    commit_id, project_root=None, file_path=None, stat_only=False, max_lines=1000
):
    """
    Retrieves commit information and patch/diff for a specific commit ID.
    """
    repo_path = get_git_repo_root(project_root)
    if not repo_path:
        return "Error: Not inside a git repository."

    if not commit_id or not str(commit_id).strip():
        return "Error: commit_id parameter is required."

    commit_id = str(commit_id).strip()
    if commit_id.startswith("-"):
        return "Security error: Git options starting with '-' are not allowed."

    if not re.match(r"^[a-zA-Z0-9_\-\./\^~@{}]+$", commit_id):
        return f"Security error: Invalid commit ID '{commit_id}'."

    show_cmd = ["git", "-C", repo_path, "show", "--stat"]
    if not stat_only:
        show_cmd.append("--patch")
    show_cmd.append(commit_id)

    if file_path:
        file_path_str = str(file_path).strip()
        if file_path_str.startswith("-"):
            return "Security error: File paths starting with '-' are not allowed."
        show_cmd.extend(["--", file_path_str])

    try:
        res = subprocess.run(
            show_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode != 0:
            err = (res.stderr or "git show failed.").strip()
            return f"Error retrieving commit '{commit_id}': {err}"

        output = res.stdout
        lines = output.splitlines()
        if max_lines and len(lines) > max_lines:
            truncated = "\n".join(lines[:max_lines])
            return f"{truncated}\n\n[Output truncated at {max_lines} lines (total {len(lines)} lines). Specify file_path or set stat_only=True to inspect specific changes.]"
        return output
    except Exception as e:
        return f"Error executing git show: {e}"


def git_grep(
    pattern,
    project_root=None,
    path=None,
    revision=None,
    context_lines=2,
    ignore_case=False,
    max_lines=500,
):
    """
    Searches repository code for pattern using git grep.
    Returns matching lines with surrounding context lines and line numbers.
    """
    repo_path = get_git_repo_root(project_root)
    if not repo_path:
        return "Error: Not inside a git repository."

    if not pattern or not str(pattern).strip():
        return "Error: pattern parameter is required."
    pattern_str = str(pattern).strip()

    try:
        context_lines = int(context_lines)
        if context_lines < 0:
            context_lines = 0
        elif context_lines > 10:
            context_lines = 10
    except (ValueError, TypeError):
        context_lines = 2

    try:
        max_lines = int(max_lines)
        if max_lines < 1:
            max_lines = 500
    except (ValueError, TypeError):
        max_lines = 500

    cmd = ["git", "-C", repo_path, "grep", "-n", f"-C{context_lines}"]
    if ignore_case:
        cmd.append("-i")
    cmd.extend(["-e", pattern_str])

    if revision is not None and str(revision).strip():
        revision_str = str(revision).strip()
        if revision_str.startswith("-"):
            return "Security error: Git options starting with '-' are not allowed."
        if not re.match(r"^[a-zA-Z0-9_\-\./\^~@{}]+$", revision_str):
            return f"Security error: Invalid revision '{revision_str}'."
        cmd.append(revision_str)

    if path is not None and str(path).strip():
        path_str = str(path).strip()
        if path_str.startswith("-"):
            return "Security error: Path starting with '-' is not allowed."
        if (
            path_str.startswith("/")
            or ".." in path_str.split(os.sep)
            or ".." in path_str.split("/")
        ):
            return "Security error: Path cannot be absolute or traverse outside repository."
        cmd.extend(["--", path_str])

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode == 1:
            return "No matches found."
        if res.returncode != 0:
            err = (res.stderr or "git grep failed.").strip()
            return f"Error executing git grep: {err}"

        output = res.stdout.rstrip()
        if not output:
            return "No matches found."

        lines = output.splitlines()
        if max_lines and len(lines) > max_lines:
            truncated = "\n".join(lines[:max_lines])
            return (
                f"{truncated}\n\n[Output truncated at {max_lines} lines (total {len(lines)} lines). "
                f"Specify path or a more specific pattern to narrow results.]"
            )
        return output
    except Exception as e:
        return f"Error executing git grep: {e}"


def git_diff(
    project_root=None,
    revision=None,
    staged=False,
    path=None,
    stat_only=False,
    max_lines=5000,
):
    """
    Shows changes between commits, commit and working tree, staged changes,
    or working tree changes within the git tree.
    """
    repo_path = get_git_repo_root(project_root)
    if not repo_path:
        return "Error: Not inside a git repository."

    try:
        max_lines = int(max_lines)
        if max_lines < 1:
            max_lines = 5000
    except (ValueError, TypeError):
        max_lines = 5000

    cmd = ["git", "-C", repo_path, "diff"]

    if stat_only:
        cmd.append("--stat")

    if staged:
        cmd.append("--cached")

    if revision is not None and str(revision).strip():
        revision_str = str(revision).strip()
        if revision_str.startswith("-"):
            return "Security error: Git options starting with '-' are not allowed."
        if not re.match(r"^[a-zA-Z0-9_\-\./\^~@{}]+$", revision_str):
            return f"Security error: Invalid revision '{revision_str}'."
        cmd.append(revision_str)

    if path is not None and str(path).strip():
        path_str = str(path).strip()
        if path_str.startswith("-"):
            return "Security error: Path starting with '-' is not allowed."
        if os.path.isabs(path_str):
            target_path = os.path.realpath(path_str)
        else:
            target_path = os.path.realpath(os.path.join(repo_path, path_str))

        try:
            if os.path.commonpath([repo_path, target_path]) != repo_path:
                return "Security error: Path cannot be outside repository."
        except ValueError:
            return "Security error: Path resolution failed or invalid cross-drive path."

        rel_path = os.path.relpath(target_path, repo_path).replace(os.sep, "/")
        cmd.extend(["--", rel_path])

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode != 0:
            err = (res.stderr or "git diff failed.").strip()
            return f"Error executing git diff: {err}"

        output = res.stdout
        if not output.strip():
            return "No changes found."

        lines = output.splitlines()
        if max_lines and len(lines) > max_lines:
            truncated = "\n".join(lines[:max_lines])
            return (
                f"{truncated}\n\n[Output truncated at {max_lines} lines (total {len(lines)} lines). "
                f"Specify path or set stat_only=True to inspect specific changes.]"
            )
        return output
    except Exception as e:
        return f"Error executing git diff: {e}"


def generate_diff_for_file(file_path, file_content, project_root=None):
    """
    Generates a unified diff comparing the existing file on disk with file_content.
    Returns (diff_text, error_message).
    - If there is an error, diff_text is None and error_message is a string.
    - If there are no changes, diff_text is "" and error_message is None.
    - If there are changes, diff_text is a unified diff string and error_message is None.
    """
    if not file_path:
        return None, "Missing file path."

    if not project_root:
        project_root = get_project_root()
    else:
        project_root = os.path.realpath(project_root)

    if os.path.isabs(file_path):
        target_path = os.path.realpath(file_path)
    else:
        target_path = os.path.realpath(os.path.join(project_root, file_path))

    try:
        if os.path.commonpath([project_root, target_path]) != project_root:
            return (
                None,
                f"Security error: Cannot modify files outside project directory: {file_path}",
            )
    except ValueError:
        return None, f"Security error: Path resolution failed for {file_path}."

    if os.path.exists(target_path) and os.path.isdir(target_path):
        return None, f"Target path '{file_path}' is a directory, not a regular file."

    relative_path = os.path.relpath(target_path, project_root).replace(os.sep, "/")
    file_exists = os.path.exists(target_path)

    original_content = ""
    if file_exists:
        try:
            with open(target_path, "r", encoding="utf-8", errors="replace") as f:
                original_content = f.read()
        except Exception as e:
            return None, f"Error reading existing file '{file_path}': {e}"

    if file_content is None:
        file_content = ""

    orig_lines = original_content.splitlines()
    new_lines = file_content.splitlines()

    if file_exists and orig_lines == new_lines:
        return "", None

    from_path = f"a/{relative_path}" if file_exists else "/dev/null"
    to_path = f"b/{relative_path}"

    diff_lines = list(
        difflib.unified_diff(
            orig_lines, new_lines, fromfile=from_path, tofile=to_path, lineterm=""
        )
    )

    if not diff_lines:
        return "", None

    diff_header = f"diff --git a/{relative_path} b/{relative_path}"
    diff_text = "\n".join([diff_header] + diff_lines) + "\n"
    return diff_text, None


def _process_x_diff_chunks(ai_generated_code, relative_path, file_exists):
    """
    Helper function to parse x-diff chunks, fix the --- and +++ paths,
    and recount/adjust the line counters in @@ headers if they are incorrect.
    """
    lines = str(ai_generated_code).strip("\n").split("\n")
    if not lines or (len(lines) == 1 and not lines[0]):
        return []

    if not lines[0].startswith("diff"):
        lines.insert(0, f"diff --git a/{relative_path} b/{relative_path}")

    fixed_lines = []
    current_hunk_header = None
    current_hunk_data = []

    def flush_hunk():
        nonlocal current_hunk_header, current_hunk_data
        if current_hunk_header is None:
            return

        minus_count = 0
        plus_count = 0
        for hl in current_hunk_data:
            if hl.startswith("-"):
                minus_count += 1
            elif hl.startswith("+"):
                plus_count += 1
            elif hl.startswith("\\"):
                pass
            else:
                minus_count += 1
                plus_count += 1

        m = re.match(
            r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$", current_hunk_header
        )
        if m:
            start_minus = m.group(1)
            start_plus = m.group(2)
            rest = m.group(3)

            new_minus_str = (
                f"{start_minus},{minus_count}" if minus_count != 1 else start_minus
            )
            new_plus_str = (
                f"{start_plus},{plus_count}" if plus_count != 1 else start_plus
            )

            fixed_header = f"@@ -{new_minus_str} +{new_plus_str} @@{rest}"
            fixed_lines.append(fixed_header)
        else:
            fixed_lines.append(current_hunk_header)

        fixed_lines.extend(current_hunk_data)
        current_hunk_header = None
        current_hunk_data = []

    for line in lines:
        if line.startswith("@@ "):
            flush_hunk()
            current_hunk_header = line
        elif current_hunk_header is not None:
            current_hunk_data.append(line)
        else:
            if line.startswith("--- "):
                path = line[4:].strip()
                if path == "/dev/null":
                    fixed_lines.append(line)
                else:
                    if not file_exists:
                        fixed_lines.append("--- /dev/null")
                    else:
                        fixed_lines.append(f"--- a/{relative_path}")
            elif line.startswith("+++ "):
                path = line[4:].strip()
                if path == "/dev/null":
                    fixed_lines.append(line)
                else:
                    fixed_lines.append(f"+++ b/{relative_path}")
            else:
                fixed_lines.append(line)

    flush_hunk()
    return fixed_lines


def normalize_patch_diff(diff_content, project_root=None):
    """
    Parses a unified diff into file chunks, validates relative paths,
    and recalculates @@ hunk counters if needed using _process_x_diff_chunks.
    Returns the normalized unified diff string.
    """
    if not diff_content or not str(diff_content).strip():
        return ""
    if not project_root:
        project_root = get_project_root()
    else:
        project_root = os.path.realpath(project_root)

    fixed_lines = []
    raw_chunks = []
    current_chunk = []
    for line in str(diff_content).strip("\n").split("\n"):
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
        return "\n".join(fixed_lines) + "\n"
    return str(diff_content)


def extract_patch_files(diff_content, project_root=None):
    """
    Parses a unified diff and extracts all target relative file paths.
    Validates that no paths attempt path traversal or escape project_root.
    Returns (list_of_relative_paths, error_message).
    """
    if not diff_content or not str(diff_content).strip():
        return [], "Patch diff content is empty."

    if not project_root:
        project_root = get_project_root()
    else:
        project_root = os.path.realpath(project_root)

    modified_files = []
    seen = set()

    for line in str(diff_content).splitlines():
        if line.startswith("--- ") or line.startswith("+++ "):
            path_part = line[4:].split("\t")[0].strip()
            if path_part == "/dev/null":
                continue
            if path_part.startswith("a/") or path_part.startswith("b/"):
                path_part = path_part[2:]

            if not path_part or path_part in seen:
                continue

            if os.path.isabs(path_part):
                return (
                    [],
                    f"Security error: Absolute file paths are not permitted in patch: {path_part}",
                )

            parts = [
                p for p in path_part.replace("\\", "/").split("/") if p and p != "."
            ]
            if ".." in parts:
                return (
                    [],
                    f"Security error: Path traversal is not permitted: {path_part}",
                )

            target_path = os.path.realpath(os.path.join(project_root, path_part))
            try:
                if os.path.commonpath([project_root, target_path]) != project_root:
                    return (
                        [],
                        f"Security error: Cannot modify files outside the project: {path_part}",
                    )
            except ValueError:
                return (
                    [],
                    f"Security error: Invalid path or cross-drive traversal for {path_part}",
                )

            seen.add(path_part)
            modified_files.append(path_part)

    if not modified_files:
        return [], "No valid target files found in patch."

    return modified_files, None


def verify_patch_in_sandbox(diff_content, project_root=None):
    """
    Safely tests applying a patch diff in an isolated temporary directory
    containing copies of only the affected target files.
    Ensures that the tool cannot modify any files outside of the jailed
    sandbox directory.

    Returns (success: bool, error_message: str | None).
    """
    if not diff_content or not str(diff_content).strip():
        return False, "Patch diff content is empty."

    if not project_root:
        project_root = get_project_root()
    else:
        project_root = os.path.realpath(project_root)

    if not os.path.isdir(project_root):
        return False, f"Project root directory does not exist: {project_root}"

    files, err = extract_patch_files(diff_content, project_root)
    if err:
        return False, err

    sandbox_dir = tempfile.mkdtemp(prefix="vimini_patch_sandbox_")
    try:
        real_sandbox = os.path.realpath(sandbox_dir)

        # Stage only target files into the sandbox with strict path containment
        for rel_path in files:
            norm_rel = os.path.normpath(rel_path)
            if norm_rel.startswith("..") or os.path.isabs(norm_rel):
                return False, f"Security error: Target path escapes sandbox: {rel_path}"

            sandbox_target = os.path.abspath(os.path.join(real_sandbox, norm_rel))
            try:
                if os.path.commonpath([real_sandbox, sandbox_target]) != real_sandbox:
                    return (
                        False,
                        f"Security error: Target path escapes sandbox: {rel_path}",
                    )
            except ValueError:
                return False, f"Security error: Invalid sandbox path for {rel_path}"

            source_target = os.path.join(project_root, norm_rel)
            real_source = os.path.realpath(source_target)

            try:
                if os.path.commonpath([project_root, real_source]) != project_root:
                    return (
                        False,
                        f"Security error: Source path escapes project: {rel_path}",
                    )
            except ValueError:
                return False, f"Security error: Invalid source path for {rel_path}"

            if os.path.exists(real_source):
                if os.path.islink(source_target):
                    link_dest = os.path.realpath(source_target)
                    try:
                        if (
                            os.path.commonpath([project_root, link_dest])
                            != project_root
                        ):
                            return (
                                False,
                                f"Security error: Symlink targets outside project: {rel_path}",
                            )
                    except ValueError:
                        return (
                            False,
                            f"Security error: Invalid symlink target for {rel_path}",
                        )

                if os.path.isfile(real_source):
                    os.makedirs(os.path.dirname(sandbox_target), exist_ok=True)
                    shutil.copy2(real_source, sandbox_target)
                elif os.path.isdir(real_source):
                    return (
                        False,
                        f"Target path '{rel_path}' is a directory, not a file.",
                    )
            else:
                os.makedirs(os.path.dirname(sandbox_target), exist_ok=True)

        # Run patch test in the sandbox
        patch_cmd = ["patch", "-p1", "-N", "-r", "-", "--batch"]
        patch_ran = False
        try:
            res = subprocess.run(
                patch_cmd,
                input=diff_content,
                encoding="utf-8",
                errors="replace",
                text=True,
                check=False,
                capture_output=True,
                cwd=real_sandbox,
                timeout=10,
            )
            patch_ran = True
            if res.returncode != 0:
                stdout_str = res.stdout.strip() if res.stdout else ""
                stderr_str = res.stderr.strip() if res.stderr else ""
                out_parts = []
                if stdout_str:
                    out_parts.append(stdout_str)
                if stderr_str:
                    out_parts.append(stderr_str)
                err_detail = "\n".join(out_parts) or f"exit code {res.returncode}"
                return False, f"Patch command failed:\n{err_detail}"
        except FileNotFoundError:
            pass
        except subprocess.TimeoutExpired:
            return False, "Patch command timed out during sandbox pre-validation."

        if not patch_ran:
            try:
                subprocess.run(
                    ["git", "init", "-q"],
                    cwd=real_sandbox,
                    check=False,
                    capture_output=True,
                    timeout=5,
                )
                git_cmd = [
                    "git",
                    "-C",
                    real_sandbox,
                    "apply",
                    "--whitespace=nowarn",
                    "-",
                ]
                res = subprocess.run(
                    git_cmd,
                    input=diff_content,
                    encoding="utf-8",
                    errors="replace",
                    text=True,
                    check=False,
                    capture_output=True,
                    timeout=10,
                )
                if res.returncode != 0:
                    err_detail = (
                        res.stderr or res.stdout or "git apply failed"
                    ).strip()
                    return False, f"Git apply failed:\n{err_detail}"
            except Exception as e:
                return False, f"Error running patch pre-validation: {e}"

        # Post-patch containment check: verify that no symlinks escaped sandbox
        for root, dirs, fnames in os.walk(real_sandbox, followlinks=False):
            for name in dirs + fnames:
                full_path = os.path.join(root, name)
                if os.path.islink(full_path):
                    link_dest = os.path.realpath(full_path)
                    try:
                        if (
                            os.path.commonpath([real_sandbox, link_dest])
                            != real_sandbox
                        ):
                            return (
                                False,
                                "Security error: Patch created a symlink escaping the sandbox.",
                            )
                    except ValueError:
                        return (
                            False,
                            "Security error: Patch created an invalid symlink.",
                        )

        return True, None
    finally:
        shutil.rmtree(sandbox_dir, ignore_errors=True)


def resolve_worktree_dir(worktree_base, repo_path=None):
    """
    Resolves the base directory for git worktrees.
    Supports:
    - '~/.var/vimini/worktree' or '~/<path>' (expanded via user home)
    - absolute paths ('/path/to/worktrees')
    - relative paths when repo_path is provided (relative to repo_path)
    """
    if not worktree_base:
        return None
    expanded = os.path.expanduser(os.path.expandvars(str(worktree_base).strip()))
    if not expanded:
        return None
    if not os.path.isabs(expanded):
        if repo_path:
            expanded = os.path.join(repo_path, expanded)
    if not os.path.isabs(expanded):
        return None
    return os.path.realpath(expanded)


@contextlib.contextmanager
def temporary_git_worktree(repo_path, ref, worktree_dir=None):
    """
    Creates a temporary git worktree detached at `ref` in the configured worktree directory.
    Yields the path to the temporary worktree.
    Cleans up the worktree and temporary directory on exit.
    If ref is None or empty, or if worktree creation fails, yields repo_path as fallback.
    If worktree_dir is not configured or set, worktrees are not allowed and yields repo_path.
    """
    if not ref or not repo_path or not os.path.exists(repo_path):
        yield repo_path
        return

    worktree_option = worktree_dir
    if worktree_option is None:
        worktree_option = get_project_config("worktree", start_dir=repo_path)

    if not worktree_option or not str(worktree_option).strip():
        logger = logging.getLogger("vimini_agent")
        logger.info(
            "Worktrees are not allowed (no worktree path configured). Falling back to repository root."
        )
        yield repo_path
        return

    resolved_base_dir = resolve_worktree_dir(worktree_option, repo_path)
    if not resolved_base_dir:
        yield repo_path
        return

    os.makedirs(resolved_base_dir, exist_ok=True)

    temp_dir = tempfile.mkdtemp(prefix="vimini_worktree_", dir=resolved_base_dir)
    worktree_path = os.path.join(temp_dir, "workspace")
    created = False
    try:
        cmd = [
            "git",
            "-C",
            repo_path,
            "worktree",
            "add",
            "--detach",
            worktree_path,
            ref,
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode == 0:
            created = True
            yield worktree_path
        else:
            logger = logging.getLogger("vimini_agent")
            err = (res.stderr or "").strip()
            logger.warning(
                f"git worktree add failed ({err}), falling back to {repo_path}"
            )
            yield repo_path
    finally:
        if created:
            subprocess.run(
                [
                    "git",
                    "-C",
                    repo_path,
                    "worktree",
                    "remove",
                    "--force",
                    worktree_path,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            subprocess.run(
                ["git", "-C", repo_path, "worktree", "prune"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        shutil.rmtree(temp_dir, ignore_errors=True)
