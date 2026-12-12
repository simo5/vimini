import os
import json
import logging

logger = logging.getLogger("vimini_agent")

DEFAULT_CONFIG_DIR = os.path.expanduser("~/.var/vimini")
DEFAULT_CONFIG_PATH = os.path.join(DEFAULT_CONFIG_DIR, "config.json")
DEFAULT_BACKEND = "Gemini"
DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_GEMINI_KEY_FILE = "~/.config/gemini.token"
DEFAULT_ANTHROPIC_KEY_FILE = "~/.config/anthropic.token"
DEFAULT_ANTHROPIC_MODEL = "claude-3-7-sonnet-20250219"
DEFAULT_ANTHROPIC_MAX_TOKENS = 4096
MIN_ANTHROPIC_THINKING_BUDGET_TOKENS = 1024
SUPPORTED_API_TYPES = {"genai", "openai", "anthropic"}
VERSIONED_API_TYPES = ("openai", "anthropic")
DEFAULT_API_VERSION = "v1"

DEFAULT_REVIEW_MAX_TURNS = 30
MIN_REVIEW_MAX_TURNS = 1
MAX_REVIEW_MAX_TURNS = 200

CHAT_INTERACTION_CHOICES = ("Pop-up", "inline")
DEFAULT_CHAT_INTERACTION = "Pop-up"

CHAT_NOTIFICATION_CHOICES = ("Off", "Terminal Bell", "aplay")
DEFAULT_CHAT_NOTIFICATION = "Off"

DEFAULT_MANAGE_TERMINAL_TITLE = False
DEFAULT_USE_STATEFUL_API = True

DEFAULT_WEB_FETCH_TIMEOUT = 30
MIN_WEB_FETCH_TIMEOUT = 1
MAX_WEB_FETCH_TIMEOUT = 120

DEFAULT_WEB_FETCH_MAX_BYTES = 262144
MIN_WEB_FETCH_MAX_BYTES = 1024
MAX_WEB_FETCH_MAX_BYTES = 2097152
DEFAULT_WEB_FETCH_ALLOW_HTTP = False

DEFAULT_UI_CONFIG = {
    "thinking_color": "DarkGray",
    "prompt_color": "DarkBlue",
    "waiting_color": "Green",
    "service_color": "Green",
    "error_color": "Red",
    "prompt_hint_color": "Green",
    "agent_request_color": "Red",
}

# Global variable holding the current configuration in memory so the config file
# is only read at plugin/agent startup or on a full reload.
_GLOBAL_CONFIG = None


def _to_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("1", "true", "yes", "on"):
            return True
        if normalized in ("0", "false", "no", "off"):
            return False
    return default


def backend_requires_api_key(backend_config):
    """
    Returns whether a backend requires an API key.

    Gemini and Anthropic always require an API key by default. OpenAI-compatible
    endpoints default to requiring one if api_key_file is defined and non-empty,
    and not requiring one if omitted (e.g. for local keyless endpoints). Explicit
    requires_api_key takes precedence if specified.
    """
    if not isinstance(backend_config, dict):
        return True
    api = str(backend_config.get("api", "genai")).strip()
    default = api in ("genai", "anthropic") or bool(backend_config.get("api_key_file"))
    return _to_bool(backend_config.get("requires_api_key"), default=default)


def get_global_config_path():
    """
    Returns the path to the global configuration file ~/.var/vimini/config.json.
    """
    return DEFAULT_CONFIG_PATH


def strip_api_version(base_url, api_version=DEFAULT_API_VERSION):
    """
    Removes a trailing API version segment (e.g. '/v1') from a base URL.

    Base URLs are stored and handled without the API version so that the
    version is applied by the backend itself, allowing future support for
    multiple API versions (and version discovery) without reconfiguration.
    """
    if not isinstance(base_url, str):
        return base_url

    url = base_url.strip().rstrip("/")
    if not url:
        return ""

    version = str(api_version or "").strip().strip("/")
    if version:
        suffix = f"/{version}"
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url


def normalize_backend_base_url(backend_config, api_version=DEFAULT_API_VERSION):
    """
    Normalizes a single backend 'base_url' in place by stripping the API
    version suffix. Returns True if the configuration was modified.
    """
    if not isinstance(backend_config, dict):
        return False

    api = str(backend_config.get("api", "")).strip()
    if api not in VERSIONED_API_TYPES:
        return False

    base_url = backend_config.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        return False

    normalized = strip_api_version(base_url, api_version=api_version)
    if normalized != base_url:
        backend_config["base_url"] = normalized
        return True
    return False


def normalize_global_config_base_urls(config):
    """
    Normalizes every OpenAI/Anthropic backend 'base_url' in a global
    configuration by stripping any legacy API version suffix. Returns True if
    any backend configuration was modified.
    """
    if not isinstance(config, dict):
        return False

    backends = config.get("backends")
    if not isinstance(backends, dict):
        return False

    changed = False
    for backend_config in backends.values():
        if normalize_backend_base_url(backend_config):
            changed = True
    return changed


def normalize_chat_interaction(value):
    """
    Normalizes a chat interaction setting to one of CHAT_INTERACTION_CHOICES,
    or returns None if value is empty/None. Raises ValueError if invalid.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Global configuration 'chat_interaction' must be a string")
    stripped = value.strip()
    for choice in CHAT_INTERACTION_CHOICES:
        if stripped.lower() == choice.lower():
            return choice
    allowed = ", ".join(CHAT_INTERACTION_CHOICES)
    raise ValueError(
        f"Global configuration 'chat_interaction' must be one of: {allowed}"
    )


def normalize_chat_notification(value):
    """
    Normalizes a chat notification setting to one of CHAT_NOTIFICATION_CHOICES,
    or returns None if value is None. Raises ValueError if invalid.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Global configuration 'chat_notification' must be a string")
    stripped = value.strip()
    for choice in CHAT_NOTIFICATION_CHOICES:
        if stripped.lower() == choice.lower():
            return choice
    allowed = ", ".join(CHAT_NOTIFICATION_CHOICES)
    raise ValueError(
        f"Global configuration 'chat_notification' must be one of: {allowed}"
    )


def normalize_manage_terminal_title(value):
    """
    Normalizes manage_terminal_title to a boolean (True/False), or returns None
    if value is None. Raises ValueError if invalid.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in ("on", "true", "yes", "1"):
            return True
        if stripped in ("off", "false", "no", "0"):
            return False
    raise ValueError("Global configuration 'manage_terminal_title' must be a boolean")


def normalize_review_max_turns(value):
    """
    Normalizes review_max_turns to an integer between MIN_REVIEW_MAX_TURNS
    and MAX_REVIEW_MAX_TURNS, or returns None if value is None.
    Raises ValueError if invalid.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Global configuration 'review_max_turns' must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as e:
        raise ValueError(
            "Global configuration 'review_max_turns' must be an integer"
        ) from e
    if parsed < MIN_REVIEW_MAX_TURNS or parsed > MAX_REVIEW_MAX_TURNS:
        raise ValueError(
            f"Global configuration 'review_max_turns' ({parsed}) must be between {MIN_REVIEW_MAX_TURNS} and {MAX_REVIEW_MAX_TURNS}"
        )
    return parsed


def get_global_review_max_turns(config=None):
    """
    Returns the configured global review_max_turns (int),
    defaulting to DEFAULT_REVIEW_MAX_TURNS (30).
    """
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return DEFAULT_REVIEW_MAX_TURNS
    if isinstance(config, dict) and config.get("review_max_turns") is not None:
        try:
            return normalize_review_max_turns(config.get("review_max_turns"))
        except ValueError:
            pass
    return DEFAULT_REVIEW_MAX_TURNS


def normalize_use_stateful_api(
    value, field_label="Global configuration 'use_stateful_api'"
):
    """
    Normalizes use_stateful_api to a boolean (True/False), or returns None
    if value is None. Raises ValueError if invalid.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in ("on", "true", "yes", "1"):
            return True
        if stripped in ("off", "false", "no", "0"):
            return False
    raise ValueError(f"{field_label} must be a boolean")


def normalize_web_fetch_timeout(value):
    """
    Normalizes web_fetch_timeout to an integer between MIN_WEB_FETCH_TIMEOUT
    and MAX_WEB_FETCH_TIMEOUT, or returns None if value is None.
    Raises ValueError if invalid.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Global configuration 'web_fetch_timeout' must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as e:
        raise ValueError(
            "Global configuration 'web_fetch_timeout' must be an integer"
        ) from e
    if parsed < MIN_WEB_FETCH_TIMEOUT or parsed > MAX_WEB_FETCH_TIMEOUT:
        raise ValueError(
            f"Global configuration 'web_fetch_timeout' ({parsed}) must be between "
            f"{MIN_WEB_FETCH_TIMEOUT} and {MAX_WEB_FETCH_TIMEOUT}"
        )
    return parsed


def normalize_web_fetch_max_bytes(value):
    """
    Normalizes web_fetch_max_bytes to an integer between MIN_WEB_FETCH_MAX_BYTES
    and MAX_WEB_FETCH_MAX_BYTES, or returns None if value is None.
    Raises ValueError if invalid.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(
            "Global configuration 'web_fetch_max_bytes' must be an integer"
        )
    try:
        parsed = int(value)
    except (TypeError, ValueError) as e:
        raise ValueError(
            "Global configuration 'web_fetch_max_bytes' must be an integer"
        ) from e
    if parsed < MIN_WEB_FETCH_MAX_BYTES or parsed > MAX_WEB_FETCH_MAX_BYTES:
        raise ValueError(
            f"Global configuration 'web_fetch_max_bytes' ({parsed}) must be between "
            f"{MIN_WEB_FETCH_MAX_BYTES} and {MAX_WEB_FETCH_MAX_BYTES}"
        )
    return parsed


def normalize_web_fetch_allow_http(value):
    """
    Normalizes web_fetch_allow_http to a boolean (True/False), or returns None
    if value is None. Raises ValueError if invalid.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in ("on", "true", "yes", "1"):
            return True
        if stripped in ("off", "false", "no", "0"):
            return False
    raise ValueError("Global configuration 'web_fetch_allow_http' must be a boolean")


def normalize_web_fetch_domains(value, field_name="web_fetch_allowed_domains"):
    """
    Normalizes a list (or comma/whitespace-separated string) of domain patterns
    for web_fetch_allowed_domains / web_fetch_blocked_domains.
    Returns None if value is None, or a list of lowercase pattern strings.
    Raises ValueError if invalid.
    """
    if value is None:
        return None
    from vimini.common.web import WebFetchError, parse_domain_patterns

    try:
        return parse_domain_patterns(value)
    except WebFetchError as e:
        raise ValueError(f"Global configuration '{field_name}': {e}") from e


def get_global_web_fetch_timeout(config=None):
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return DEFAULT_WEB_FETCH_TIMEOUT
    if isinstance(config, dict) and config.get("web_fetch_timeout") is not None:
        try:
            return normalize_web_fetch_timeout(config.get("web_fetch_timeout"))
        except ValueError:
            pass
    return DEFAULT_WEB_FETCH_TIMEOUT


def get_global_web_fetch_max_bytes(config=None):
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return DEFAULT_WEB_FETCH_MAX_BYTES
    if isinstance(config, dict) and config.get("web_fetch_max_bytes") is not None:
        try:
            return normalize_web_fetch_max_bytes(config.get("web_fetch_max_bytes"))
        except ValueError:
            pass
    return DEFAULT_WEB_FETCH_MAX_BYTES


def get_global_web_fetch_allow_http(config=None):
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return DEFAULT_WEB_FETCH_ALLOW_HTTP
    if isinstance(config, dict) and config.get("web_fetch_allow_http") is not None:
        try:
            return normalize_web_fetch_allow_http(config.get("web_fetch_allow_http"))
        except ValueError:
            pass
    return DEFAULT_WEB_FETCH_ALLOW_HTTP


def get_global_web_fetch_allowed_domains(config=None):
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return []
    if isinstance(config, dict) and config.get("web_fetch_allowed_domains") is not None:
        try:
            return normalize_web_fetch_domains(
                config.get("web_fetch_allowed_domains"), "web_fetch_allowed_domains"
            )
        except ValueError:
            pass
    return []


def get_global_web_fetch_blocked_domains(config=None):
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return []
    if isinstance(config, dict) and config.get("web_fetch_blocked_domains") is not None:
        try:
            return normalize_web_fetch_domains(
                config.get("web_fetch_blocked_domains"), "web_fetch_blocked_domains"
            )
        except ValueError:
            pass
    return []


def create_default_global_config(default_model=None, api_key_file=None):
    """
    Generates a default v1 configuration dictionary.
    """
    return {
        "default_backend": DEFAULT_BACKEND,
        "chat_interaction": DEFAULT_CHAT_INTERACTION,
        "chat_notification": DEFAULT_CHAT_NOTIFICATION,
        "manage_terminal_title": DEFAULT_MANAGE_TERMINAL_TITLE,
        "use_stateful_api": DEFAULT_USE_STATEFUL_API,
        "backends": {
            DEFAULT_BACKEND: {
                "api": "genai",
                "api_key_file": api_key_file or DEFAULT_GEMINI_KEY_FILE,
                "default_model": default_model or DEFAULT_MODEL,
            }
        },
        "ui": dict(DEFAULT_UI_CONFIG),
    }


def parse_positive_int(value, field_name, backend_name=None):
    prefix = (
        f"Backend '{backend_name}' '{field_name}'"
        if backend_name
        else f"Invalid '{field_name}'"
    )
    if isinstance(value, bool):
        raise ValueError(f"{prefix} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{prefix} must be a positive integer") from e
    if parsed <= 0:
        raise ValueError(f"{prefix} must be a positive integer")
    return parsed


def validate_global_config(config):
    """
    Validates the structure of global configuration data.
    Raises ValueError if invalid.
    """
    if not isinstance(config, dict):
        raise ValueError(
            f"Global configuration must be a dictionary, got {type(config).__name__}"
        )

    backends = config.get("backends")
    if not isinstance(backends, dict) or not backends:
        raise ValueError(
            "Global configuration must contain a non-empty 'backends' dictionary"
        )

    # 'active_backend' is a runtime-only variable; if it exists in the stored
    # configuration (e.g. from an older config file), ignore it without removing it.
    if "default_backend" in config or "active_backend" not in config:
        default_backend = config.get("default_backend")
        if not isinstance(default_backend, str) or not default_backend.strip():
            raise ValueError(
                "Global configuration must specify a non-empty 'default_backend'"
            )
        if default_backend not in backends:
            raise ValueError(
                f"Default backend '{default_backend}' is not defined in 'backends'"
            )

    for name, backend_info in backends.items():
        if not isinstance(backend_info, dict):
            raise ValueError(f"Backend configuration for '{name}' must be a dictionary")
        api = backend_info.get("api")
        if not isinstance(api, str) or not api.strip():
            raise ValueError(f"Backend '{name}' must specify a non-empty 'api' type")
        api = api.strip()
        if api not in SUPPORTED_API_TYPES:
            supported = ", ".join(sorted(SUPPORTED_API_TYPES))
            raise ValueError(
                f"Backend '{name}' api '{api}' is not supported. Supported APIs: {supported}"
            )
        requires_key = backend_requires_api_key(backend_info)
        key_file = backend_info.get("api_key_file")
        if key_file is not None and not isinstance(key_file, str):
            raise ValueError(
                f"Backend '{name}' 'api_key_file' must be a string path if specified"
            )
        if requires_key and (not isinstance(key_file, str) or not key_file.strip()):
            raise ValueError(
                f"Backend '{name}' must specify a non-empty 'api_key_file'"
            )
        default_model = backend_info.get("default_model")
        if api in ("openai", "anthropic") and (
            not isinstance(default_model, str) or not default_model.strip()
        ):
            raise ValueError(
                f"Backend '{name}' must specify a non-empty 'default_model'"
            )

        raw_max_tokens = backend_info.get("max_tokens")
        resolved_max_tokens = DEFAULT_ANTHROPIC_MAX_TOKENS
        if raw_max_tokens is not None:
            resolved_max_tokens = parse_positive_int(
                raw_max_tokens, "max_tokens", backend_name=name
            )

        raw_thinking_budget = backend_info.get("thinking_budget_tokens")
        if raw_thinking_budget is not None:
            resolved_budget = parse_positive_int(
                raw_thinking_budget, "thinking_budget_tokens", backend_name=name
            )
            if resolved_budget < MIN_ANTHROPIC_THINKING_BUDGET_TOKENS:
                raise ValueError(
                    f"Backend '{name}' 'thinking_budget_tokens' ({resolved_budget}) "
                    f"must be at least {MIN_ANTHROPIC_THINKING_BUDGET_TOKENS}"
                )
            if resolved_budget >= resolved_max_tokens:
                raise ValueError(
                    f"Backend '{name}' 'thinking_budget_tokens' ({resolved_budget}) "
                    f"must be less than 'max_tokens' ({resolved_max_tokens})"
                )

        if (
            "use_stateful_api" in backend_info
            and backend_info["use_stateful_api"] is not None
        ):
            backend_info["use_stateful_api"] = normalize_use_stateful_api(
                backend_info["use_stateful_api"],
                field_label=f"Backend '{name}' 'use_stateful_api'",
            )

    ui = config.get("ui")
    if ui is not None:
        if not isinstance(ui, dict):
            raise ValueError("Global configuration 'ui' must be a dictionary")
        for key, val in ui.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(
                    "Global configuration 'ui' keys must be non-empty strings"
                )
            if val is not None and not isinstance(val, str):
                raise ValueError(f"Global configuration 'ui.{key}' must be a string")

    if "review_max_turns" in config and config["review_max_turns"] is not None:
        config["review_max_turns"] = normalize_review_max_turns(
            config["review_max_turns"]
        )

    if "chat_interaction" in config and config["chat_interaction"] is not None:
        config["chat_interaction"] = normalize_chat_interaction(
            config["chat_interaction"]
        )
    if "chat_notification" in config and config["chat_notification"] is not None:
        config["chat_notification"] = normalize_chat_notification(
            config["chat_notification"]
        )
    if (
        "manage_terminal_title" in config
        and config["manage_terminal_title"] is not None
    ):
        config["manage_terminal_title"] = normalize_manage_terminal_title(
            config["manage_terminal_title"]
        )
    if "use_stateful_api" in config and config["use_stateful_api"] is not None:
        config["use_stateful_api"] = normalize_use_stateful_api(
            config["use_stateful_api"]
        )
    if "web_fetch_timeout" in config and config["web_fetch_timeout"] is not None:
        config["web_fetch_timeout"] = normalize_web_fetch_timeout(
            config["web_fetch_timeout"]
        )
    if "web_fetch_max_bytes" in config and config["web_fetch_max_bytes"] is not None:
        config["web_fetch_max_bytes"] = normalize_web_fetch_max_bytes(
            config["web_fetch_max_bytes"]
        )
    if "web_fetch_allow_http" in config and config["web_fetch_allow_http"] is not None:
        config["web_fetch_allow_http"] = normalize_web_fetch_allow_http(
            config["web_fetch_allow_http"]
        )
    if (
        "web_fetch_allowed_domains" in config
        and config["web_fetch_allowed_domains"] is not None
    ):
        config["web_fetch_allowed_domains"] = normalize_web_fetch_domains(
            config["web_fetch_allowed_domains"],
            field_name="web_fetch_allowed_domains",
        )
    if (
        "web_fetch_blocked_domains" in config
        and config["web_fetch_blocked_domains"] is not None
    ):
        config["web_fetch_blocked_domains"] = normalize_web_fetch_domains(
            config["web_fetch_blocked_domains"],
            field_name="web_fetch_blocked_domains",
        )
    return config


def set_global_config(config):
    """
    Sets the in-memory global configuration dictionary.
    """
    global _GLOBAL_CONFIG
    _GLOBAL_CONFIG = config
    return _GLOBAL_CONFIG


def get_global_config(config_path=None, default_model=None, api_key_file=None):
    """
    Returns the current in-memory global configuration dictionary.
    If not yet loaded into memory (or if a specific config_path is requested),
    loads it once via load_global_config().
    """
    global _GLOBAL_CONFIG
    if config_path is not None:
        return load_global_config(
            config_path=config_path,
            default_model=default_model,
            api_key_file=api_key_file,
        )
    if _GLOBAL_CONFIG is None:
        _GLOBAL_CONFIG = load_global_config(
            default_model=default_model, api_key_file=api_key_file
        )
    return _GLOBAL_CONFIG


def load_global_config(config_path=None, default_model=None, api_key_file=None):
    """
    Loads configuration from ~/.var/vimini/config.json into the in-memory
    global configuration variable.
    If the file does not exist, generates a default v1 config, saves it, and returns it.
    """
    global _GLOBAL_CONFIG
    target_path = (
        os.path.realpath(os.path.expanduser(config_path))
        if config_path
        else DEFAULT_CONFIG_PATH
    )

    if not os.path.exists(target_path):
        default_config = create_default_global_config(
            default_model=default_model, api_key_file=api_key_file
        )
        save_global_config(default_config, config_path=target_path)
        if config_path is None:
            _GLOBAL_CONFIG = default_config
        return default_config

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise ValueError(
            f"Failed to parse global configuration file '{target_path}': {e}"
        )

    config = validate_global_config(data)

    # Migrate legacy base_url values that still embed the API version so the
    # stored configuration remains version agnostic.
    if normalize_global_config_base_urls(config):
        try:
            save_global_config(config, config_path=target_path)
        except Exception as e:
            logger.warning(
                f"Failed to persist normalized base_url values to '{target_path}': {e}"
            )

    if config_path is None:
        _GLOBAL_CONFIG = config
    return config


def save_global_config(config, config_path=None):
    """
    Saves the global configuration dictionary to ~/.var/vimini/config.json
    and updates the in-memory global configuration variable.
    """
    global _GLOBAL_CONFIG
    target_path = (
        os.path.realpath(os.path.expanduser(config_path))
        if config_path
        else DEFAULT_CONFIG_PATH
    )

    validate_global_config(config)

    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    temp_target = f"{target_path}.tmp.{os.getpid()}"
    try:
        with open(temp_target, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
            f.write("\n")
        os.replace(temp_target, target_path)
    finally:
        if os.path.exists(temp_target):
            try:
                os.remove(temp_target)
            except OSError:
                pass

    default_real_path = os.path.realpath(os.path.expanduser(DEFAULT_CONFIG_PATH))
    if config_path is None or target_path == default_real_path:
        _GLOBAL_CONFIG = config

    return True


def get_default_backend(config):
    """
    Returns the name of the default backend configured for startup.
    Ignores any 'active_backend' key if present in the configuration.
    """
    if isinstance(config, dict):
        default_backend = config.get("default_backend")
        if isinstance(default_backend, str) and default_backend.strip():
            return default_backend.strip()
        backends = config.get("backends")
        if isinstance(backends, dict) and backends:
            if DEFAULT_BACKEND in backends:
                return DEFAULT_BACKEND
            return next(iter(backends.keys()))
    return DEFAULT_BACKEND


def get_global_chat_interaction(config=None):
    """
    Returns the configured global chat interaction mode ('Pop-up' or 'inline'),
    defaulting to DEFAULT_CHAT_INTERACTION ('Pop-up').
    """
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return DEFAULT_CHAT_INTERACTION
    if isinstance(config, dict):
        val = config.get("chat_interaction")
        if val is not None:
            try:
                normalized = normalize_chat_interaction(val)
                if normalized:
                    return normalized
            except ValueError:
                pass
    return DEFAULT_CHAT_INTERACTION


def get_global_chat_notification(config=None):
    """
    Returns the configured global chat notification mode ('Off',
    'Terminal Bell', or 'aplay'), defaulting to DEFAULT_CHAT_NOTIFICATION ('Off').
    """
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return DEFAULT_CHAT_NOTIFICATION
    if isinstance(config, dict):
        val = config.get("chat_notification")
        if val is not None:
            try:
                normalized = normalize_chat_notification(val)
                if normalized:
                    return normalized
            except ValueError:
                pass
    return DEFAULT_CHAT_NOTIFICATION


def get_global_manage_terminal_title(config=None):
    """
    Returns whether Vimini should manage the terminal title (bool),
    defaulting to DEFAULT_MANAGE_TERMINAL_TITLE (False).
    """
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return DEFAULT_MANAGE_TERMINAL_TITLE
    if isinstance(config, dict):
        val = config.get("manage_terminal_title")
        if val is not None:
            try:
                normalized = normalize_manage_terminal_title(val)
                if normalized is not None:
                    return normalized
            except ValueError:
                pass
    return DEFAULT_MANAGE_TERMINAL_TITLE


def get_global_use_stateful_api(config=None):
    """
    Returns whether Vimini should prefer stateful server-side chat APIs when
    supported (bool), defaulting to DEFAULT_USE_STATEFUL_API (True).
    """
    if config is None:
        try:
            config = get_global_config()
        except Exception:
            return DEFAULT_USE_STATEFUL_API
    if isinstance(config, dict):
        val = config.get("use_stateful_api")
        if val is not None:
            try:
                normalized = normalize_use_stateful_api(val)
                if normalized is not None:
                    return normalized
            except ValueError:
                pass
    return DEFAULT_USE_STATEFUL_API


def backend_use_stateful_api(backend_config, global_config=None):
    """
    Resolves whether a backend should use stateful server-side chat APIs.
    An explicit per-backend 'use_stateful_api' setting takes precedence over
    the global 'use_stateful_api' setting (which defaults to True).
    """
    if isinstance(backend_config, dict):
        val = backend_config.get("use_stateful_api")
        if val is not None:
            try:
                normalized = normalize_use_stateful_api(val)
                if normalized is not None:
                    return normalized
            except ValueError:
                pass
    return get_global_use_stateful_api(global_config)


def get_default_backend_config(config):
    """
    Returns a tuple (backend_name, backend_config_dict) for the default backend.
    """
    if not isinstance(config, dict):
        return None, None
    name = get_default_backend(config)
    backends = config.get("backends", {})
    return name, backends.get(name)


def set_default_backend(backend_name, config=None, config_path=None):
    """
    Updates the default_backend in the configuration and saves the changes.
    """
    target_path = (
        os.path.realpath(os.path.expanduser(config_path))
        if config_path
        else DEFAULT_CONFIG_PATH
    )

    if config is None:
        if config_path is None:
            config = get_global_config()
        else:
            config = load_global_config(config_path=target_path)

    backends = config.get("backends", {})
    if backend_name not in backends:
        available = list(backends.keys())
        raise ValueError(
            f"Backend '{backend_name}' not found. Available backends: {available}"
        )

    config["default_backend"] = backend_name
    save_global_config(config, config_path=target_path)
    return config


def load_backend_api_key(backend_config):
    """
    Loads API key for a backend from its configured api_key_file.
    """
    if not isinstance(backend_config, dict):
        return None

    api_key_file = backend_config.get("api_key_file")
    if not api_key_file:
        return None

    expanded_path = os.path.expanduser(api_key_file)
    if os.path.exists(expanded_path):
        try:
            with open(expanded_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
                return content if content else None
        except Exception as e:
            logger.error(f"Error reading API key file '{expanded_path}': {e}")
            raise RuntimeError(f"Error reading API key file '{expanded_path}': {e}")

    return None
