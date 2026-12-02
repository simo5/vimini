import vim
import os, subprocess, time, io, logging, inspect, json
import threading
import queue
from vimini.common.genai import (
    get_client as create_genai_client,
    load_api_key,
    create_generation_config,
)

# Module-level variables to store the API key file, model name, and client instance.
_API_KEY_FILE = None
_BACKEND = None
_MODEL = None
_MODEL_NAME = None
_GENAI_CLIENT = None  # Global, lazily-initialized client.
_REPO_NAME_CACHE = None  # Cache for the git repository directory name.
_REPO_ROOT_CACHE = None  # Cache for the git repository root path.
_LOGGER = None

_STATUS_BUFFER_NAME = "Vimini Status"

# --- Async Job Management ---
_JOB_QUEUE = queue.Queue()
_JOB_COUNTER = 0
_ACTIVE_JOBS = {}
_JOB_NAMES = {}
_JOB_CLIENTS = {}


def to_str(val):
    """
    Converts a value (str, bytes, int) to a string safely.
    """
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val) if val is not None else ""


def find_buffer_by_job_id(job_id, name_hint=None):
    """
    Finds a buffer by its vimini_job_id variable or optional buffer name pattern.
    """
    if job_id is None:
        return None
    target_id = to_str(job_id)
    try:
        # First pass: exact vimini_job_id match takes priority over name hints.
        for buf in vim.buffers:
            try:
                bid = buf.vars.get("vimini_job_id")
                if bid is not None and to_str(bid) == target_id:
                    return buf
            except Exception:
                pass
        # Second pass: fallback to buffer name hint if vimini_job_id was not set.
        if name_hint:
            for buf in vim.buffers:
                if buf.name and f"[{target_id}] {name_hint}" in buf.name:
                    return buf
    except Exception:
        pass
    return None


def write_to_buffer(
    buffer_or_number,
    content,
    clear=False,
    append_to_last=False,
    lock_unmodifiable=False,
    redraw=False,
):
    """
    Safely writes or appends content to a Vim buffer.
    Handles string or list of lines, modifiable protection,
    window auto-scrolling across splits, and redraw.
    """
    if buffer_or_number is None or buffer_or_number == -1:
        return

    buf = None
    if isinstance(buffer_or_number, int):
        for b in vim.buffers:
            if b.number == buffer_or_number:
                buf = b
                break
    else:
        buf = buffer_or_number

    if buf is None:
        return

    try:
        was_modifiable = bool(buf.options["modifiable"])
    except Exception:
        was_modifiable = True
    try:
        buf.options["modifiable"] = 1
    except Exception:
        pass

    try:
        if isinstance(content, str):
            lines = content.split("\n")
        elif isinstance(content, (list, tuple)):
            lines = []
            for item in content:
                if isinstance(item, str):
                    lines.extend(item.split("\n"))
                else:
                    lines.append(str(item))
        else:
            lines = [str(content)]

        if not lines:
            return

        if clear:
            buf[:] = lines
        else:
            if append_to_last:
                if len(buf) > 0 and (
                    str(buf[-1]).startswith("Agent Requested:")
                    or str(buf[-1]).startswith("Agent Request:")
                ):
                    if lines and lines[0] != "":
                        lines.insert(0, "")
                if len(buf) > 0:
                    buf[-1] += lines[0]
                else:
                    buf[:] = [lines[0]]
                if len(lines) > 1:
                    buf.append(lines[1:])
            else:
                if len(buf) == 1 and buf[0] == "":
                    buf[:] = lines
                else:
                    buf.append(lines)

        # Scroll matching window to bottom
        _scroll_buffer_windows(buf)

        if redraw:
            vim.command("redraw")
    except Exception as e:
        log_info(f"Error writing to buffer {getattr(buf, 'number', '?')}: {e}")
    finally:
        if lock_unmodifiable or not was_modifiable:
            try:
                buf.options["modifiable"] = 0
            except Exception:
                pass


def _scroll_buffer_windows(buf):
    """Scrolls any window displaying the buffer to the bottom."""
    try:
        buf_win_nr = None
        curr_win_nr = None
        for w in vim.windows:
            if getattr(w.buffer, "number", None) == buf.number:
                buf_win_nr = getattr(w, "number", None)
            if w == vim.current.window:
                curr_win_nr = getattr(w, "number", None)

        if buf_win_nr is not None:
            if curr_win_nr == buf_win_nr:
                vim.command("normal! G")
            else:
                vim.command(f"noautocmd {buf_win_nr}wincmd w")
                vim.command("normal! G")
                if curr_win_nr is not None:
                    vim.command(f"noautocmd {curr_win_nr}wincmd w")
    except Exception:
        pass


def send_channel_request(req_dict, silent=False):
    if not vim.eval(
        "exists('g:vimini_channel') && type(g:vimini_channel) == v:t_channel && ch_status(g:vimini_channel) ==# 'open'"
    ):
        if not silent:
            display_message("Error: Agent server channel is not open.", error=True)
        return False
    try:
        log_info(f"Sending channel request: {req_dict}")
        safe_json = json.dumps(req_dict, default=to_str)
        vim.command(
            f"call ch_sendexpr(g:vimini_channel, json_decode({json.dumps(safe_json)}))"
        )
        return True
    except Exception as e:
        if not silent:
            display_message(f"Error sending channel request: {e}", error=True)
        return False


def get_api_key():
    return load_api_key(api_key_file=_API_KEY_FILE)


def get_client():
    """
    Lazily initializes and returns the global genai.Client instance.
    """
    global _GENAI_CLIENT
    if _GENAI_CLIENT is None:
        api_key = get_api_key()
        if not api_key:
            vim.command(
                "echoerr '[Vimini] API key not found. Please store it in ~/.config/gemini.token'"
            )
            return None
        try:
            vim.command("echo '[Vimini] Initializing API client...'")
            vim.command("redraw")
            _GENAI_CLIENT = create_genai_client(api_key=api_key)
            vim.command("echo ''")  # Clear the message
        except Exception as e:
            vim.command(f"echoerr '[Vimini] Error creating API client: {e}'")
            return None
    return _GENAI_CLIENT


def get_model_name():
    """
    Returns the resolved model name for the current _MODEL.
    Uses the API to resolve it if _MODEL_NAME is not yet set.
    """
    global _MODEL_NAME
    if _MODEL_NAME is not None:
        return _MODEL_NAME
    if not _MODEL:
        return _MODEL

    backend = _BACKEND
    api_type = None
    try:
        from vimini.common.config import get_global_config, get_default_backend

        cfg = get_global_config()
        backend = backend or get_default_backend(cfg)
        b_cfg = cfg.get("backends", {}).get(backend)
        if isinstance(b_cfg, dict):
            api_type = b_cfg.get("api", "genai")
    except Exception:
        pass

    if api_type is not None and api_type != "genai":
        return _MODEL
    if api_type is None and backend and backend != "Gemini":
        return _MODEL

    client = get_client()
    if not client:
        return _MODEL

    try:
        model_info = client.models.get(model=_MODEL)
        _MODEL_NAME = model_info.display_name
    except Exception as e:
        log_info(f"Failed to resolve model name for '{_MODEL}': {e}")
        _MODEL_NAME = _MODEL

    return _MODEL_NAME


def setup_highlights(config=None):
    """
    Applies Vimini syntax highlight groups across buffers.
    Uses colors from the provided config or global configuration's 'ui' preferences,
    falling back to standard defaults.
    """
    ui_cfg = {}
    if config is not None and isinstance(config, dict):
        ui_cfg = config.get("ui") or {}
    else:
        try:
            from vimini.common.config import get_global_config

            cfg = get_global_config()
            ui_cfg = cfg.get("ui") or {}
        except Exception:
            ui_cfg = {}

    if not isinstance(ui_cfg, dict):
        ui_cfg = {}

    from vimini.common.config import DEFAULT_UI_CONFIG

    def _build_highlight_command(group, color_val, is_custom, extra=""):
        default_clause = "" if is_custom else "default "
        if "=" in str(color_val):
            attrs = f"{color_val} {extra}".strip()
        else:
            attrs = f"ctermfg={color_val} guifg={color_val} {extra}".strip()
        return f"highlight {default_clause}{group} {attrs}"

    def _is_custom(field):
        return (
            field in ui_cfg
            and bool(ui_cfg[field])
            and ui_cfg[field] != DEFAULT_UI_CONFIG.get(field)
        )

    thinking_color = ui_cfg.get("thinking_color") or DEFAULT_UI_CONFIG["thinking_color"]
    is_custom_thinking = _is_custom("thinking_color")

    prompt_color = ui_cfg.get("prompt_color") or DEFAULT_UI_CONFIG["prompt_color"]
    is_custom_prompt = _is_custom("prompt_color")

    waiting_color = ui_cfg.get("waiting_color") or DEFAULT_UI_CONFIG["waiting_color"]
    is_custom_waiting = _is_custom("waiting_color")

    service_color = ui_cfg.get("service_color") or DEFAULT_UI_CONFIG["service_color"]
    is_custom_service = _is_custom("service_color")

    error_color = ui_cfg.get("error_color") or DEFAULT_UI_CONFIG["error_color"]
    is_custom_error = _is_custom("error_color")

    prompt_hint_color = (
        ui_cfg.get("prompt_hint_color") or DEFAULT_UI_CONFIG["prompt_hint_color"]
    )
    is_custom_hint = _is_custom("prompt_hint_color")

    agent_request_color = (
        ui_cfg.get("agent_request_color") or DEFAULT_UI_CONFIG["agent_request_color"]
    )
    is_custom_agent_request = _is_custom("agent_request_color")

    cmds = [
        _build_highlight_command("ViminiWaiting", waiting_color, is_custom_waiting),
        _build_highlight_command("ViminiPrompt", prompt_color, is_custom_prompt),
        _build_highlight_command("ViminiThinking", thinking_color, is_custom_thinking),
        _build_highlight_command(
            "ViminiService", service_color, is_custom_service, "cterm=italic gui=italic"
        ),
        _build_highlight_command(
            "ViminiError", error_color, is_custom_error, "cterm=italic gui=italic"
        ),
        _build_highlight_command(
            "ViminiPromptHint",
            prompt_hint_color,
            is_custom_hint,
            "cterm=italic gui=italic",
        ),
        _build_highlight_command(
            "ViminiAgentRequest", agent_request_color, is_custom_agent_request
        ),
    ]
    for cmd in cmds:
        try:
            vim.command(cmd)
        except Exception:
            pass


def _decode_getchar_result(answer_code):
    """
    Decodes a Vim getchar() return value into a single character string,
    or returns "" for special/non-character keys so they are ignored.
    """
    if isinstance(answer_code, int):
        try:
            return chr(answer_code)
        except (ValueError, OverflowError):
            return ""
    if isinstance(answer_code, bytes):
        try:
            answer_code = answer_code.decode("utf-8", errors="ignore")
        except Exception:
            return ""
    if isinstance(answer_code, str):
        if not answer_code:
            return ""
        try:
            return chr(int(answer_code.strip()))
        except (ValueError, TypeError):
            if len(answer_code) == 1:
                return answer_code
            return ""
    return ""


def prompt_popup_choice(
    popup_content, title="", valid_keys=("y", "n"), popup_options=None
):
    """
    Displays a Vim popup dialog and waits strictly until one of `valid_keys`
    (matched case-insensitively) is pressed, ignoring all other keys.
    Returns the matched key in lowercase.
    """
    opts = {
        "title": title,
        "line": 0,
        "col": 0,
        "minwidth": 40,
        "maxwidth": 80,
        "padding": [1, 2, 1, 2],
        "border": [1, 1, 1, 1],
        "borderchars": ["─", "│", "─", "│", "╭", "╮", "╯", "╰"],
        "close": "none",
        "zindex": 200,
    }
    if popup_options:
        opts.update(popup_options)

    valid_key_set = {str(k).lower() for k in valid_keys}
    popup_id = vim.eval(f"popup_create({json.dumps(popup_content)}, {opts})")
    vim.command("redraw!")
    try:
        while True:
            answer_code = vim.eval("getchar()")
            if answer_code is None:
                raise RuntimeError("getchar() returned None")
            answer_char = _decode_getchar_result(answer_code)
            if answer_char and answer_char.lower() in valid_key_set:
                return answer_char.lower()
    finally:
        try:
            p_id = int(popup_id)
        except (ValueError, TypeError):
            p_id = 1
        if p_id > 0:
            try:
                vim.eval(f"popup_close({p_id})")
                vim.command("redraw!")
            except Exception:
                pass


def new_split(split_method=None):
    """Creates a new split using the user's preferred method or the specified split_method."""
    if split_method is None:
        try:
            split_method = vim.eval("get(g:, 'vimini_split_method', 'vertical')")
        except (vim.error, AttributeError):
            split_method = "vertical"  # Fallback for non-vim environments

    if str(split_method).lower() in ("horizontal", "below", "belowright"):
        vim.command("belowright new")
    else:
        vim.command("vnew")


def get_git_repo_root():
    """
    Finds the root directory of the git repository for the current buffer.
    Returns the repository root path on success, or None on failure.

    Args:
        silent (bool): If True, suppress error messages on failure.
    """
    current_file_path = vim.current.buffer.name
    if not current_file_path:
        return None

    # Determine the root of the git repository from the current file's directory.
    start_dir = os.path.dirname(current_file_path) or "."
    rev_parse_cmd = ["git", "-C", start_dir, "rev-parse", "--show-toplevel"]

    try:
        repo_path_result = subprocess.run(
            rev_parse_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except Exception as e:
        message = "Git command not found or failed."
        log_info(f"ERROR: {message} Exception: {e}")
        return None

    if repo_path_result.returncode != 0:
        message = "Git command not found or failed."
        log_info(f"ERROR: {message} Error: {repo_path_result.stderr}")
        return None

    return repo_path_result.stdout.strip()


def get_git_repo_name():
    """
    Fetches and caches the name of the directory of the current git repository.
    Also caches the full path to the repo root for reuse by other functions.
    Returns "temp" if not in a git repository.
    """
    global _REPO_NAME_CACHE, _REPO_ROOT_CACHE
    if _REPO_NAME_CACHE is not None:
        return _REPO_NAME_CACHE

    # Call get_git_repo_root silently to avoid error message recursion,
    # as this function is used within display_message itself.
    repo_path = get_git_repo_root()

    if repo_path:
        _REPO_ROOT_CACHE = repo_path
        _REPO_NAME_CACHE = os.path.basename(repo_path)
    else:
        _REPO_ROOT_CACHE = None
        _REPO_NAME_CACHE = "temp"

    return _REPO_NAME_CACHE


def get_relative_path(file_path, repo_name=None, git_root=None):
    """
    Computes a path for a file relative to its git repository root,
    or to the user's home directory as a fallback.
    Prepends the capitalized git repo name or 'HOME' to the path.
    """
    if repo_name is None:
        repo_name = get_git_repo_name()
    if git_root is None:
        git_root = _REPO_ROOT_CACHE or get_git_repo_root()

    from vimini.common.util import get_relative_path as common_get_relative_path

    return common_get_relative_path(file_path, repo_name=repo_name, git_root=git_root)


def get_absolute_path_from_api_path(api_path):
    """
    Inverse of get_relative_path. Converts a path from the API format
    (e.g., 'REPO:src/main.py') back to an absolute path on the local filesystem.
    """
    if not api_path:
        return ""

    project_root = get_git_repo_root() or os.getcwd()

    if ":" not in api_path:
        # Fallback for paths without a prefix: assume relative to project root.
        return os.path.join(project_root, api_path)

    prefix, relative_path = api_path.split(":", 1)

    # This ensures the caches are populated
    repo_name = get_git_repo_name()
    git_root = _REPO_ROOT_CACHE  # Populated by get_git_repo_name()

    if git_root and prefix == repo_name.upper():
        return os.path.join(git_root, relative_path)

    if prefix == "HOME":
        home_dir = os.path.expanduser("~")
        return os.path.join(home_dir, relative_path)

    # If the prefix doesn't match, it might be a new file within the project.
    # Treat the whole string as a path relative to the project root. This
    # handles cases where the model returns a simple relative path for a new file.
    return os.path.join(project_root, api_path)


def log_info(message):
    """Writes a message to the logger if it's enabled."""
    if _LOGGER:
        _LOGGER.info(str(message))


def display_message(
    message, error=False, history=False, filename=None, line_number=None
):
    """
    Displays a message to the user in the Vim command line.
    If an error, it also writes the message to the log file if enabled.
    This function automatically determines the caller's filename and line number
    for logging purposes if they are not provided.

    Args:
        message (str): The message to display.
        error (bool): If True, display as an error message.
        history (bool): If True (and not an error), save to message history.
        filename (str, optional): The source file of the message for logging.
        line_number (int, optional): The line number of the message for logging.
    """
    if filename is None or line_number is None:
        try:
            # stack()[0] is current frame (display_message), stack()[1] is the caller's frame.
            caller_frame_record = inspect.stack()[1]
            frame = caller_frame_record[0]
            info = inspect.getframeinfo(frame)
            filename = info.filename
            line_number = info.lineno
        except (IndexError, AttributeError):
            # If we can't get caller info, just proceed without it.
            filename, line_number = None, None

    # Escape single quotes and newlines to prevent breaking the Vim command string.
    safe_message = str(message).replace("'", '"').replace("\n", " ").replace("\r", "")

    prefix = f"[Vimini ({get_git_repo_name()})]"
    full_message = f"{prefix} {safe_message}"

    log_context = ""
    if filename and line_number:
        log_context = f"[{os.path.basename(filename)}:{line_number}] "

    if error:
        command = "echoerr"
        # Copy the error message to the logger if it's enabled.
        log_info(f"ERROR: {log_context}{message}")
    elif history:
        command = "echom"
    else:
        # Use 'echo' for transient messages that don't need to be in history.
        command = "echo"

    try:
        if error:
            vim.command(f"echohl ErrorMsg | echomsg '{full_message}' | echohl None")
        else:
            vim.command(f"{command} '{full_message}'")
        # For transient messages, redraw to show them immediately without a 'Press ENTER' prompt.
        if not error and not history:
            vim.command("redraw")
    except vim.error as e:
        # Fallback in case the vim command fails. This is unlikely but good practice.
        print(f"Vimini Fallback: {full_message} (vim.command failed: {e})")
        log_info(
            f"ERROR: {log_context}vim.command failed for message: '{full_message}'. Details: {e}"
        )


def create_generation_kwargs(
    contents,
    verbose=False,
    response_mime_type=None,
    response_schema=None,
    **kwargs,
):
    """
    Creates a dictionary of keyword arguments for the Gemini API's
    generate_content and generate_content_stream methods.

    Args:
        contents: The prompt/contents for the API call.
        verbose (bool, optional): If True, enables streaming of 'thoughts'.
        response_mime_type (str, optional): The desired MIME type for the response.
        response_schema (types.Schema, optional): The desired response schema.

    Returns:
        dict: A dictionary of keyword arguments for the API call.
    """
    generation_config = create_generation_config(
        verbose=verbose,
        response_mime_type=response_mime_type,
        response_schema=response_schema,
        disable_function_calling=True,
        **kwargs,
    )

    return {"model": _MODEL, "contents": contents, "config": generation_config}


def is_buffer_modified(buffer=None):
    """
    Checks if a given buffer (or the current one) has unsaved modifications.

    Args:
        buffer (vim.Buffer, optional): The buffer to check. Defaults to vim.current.buffer.

    Returns:
        bool: True if the buffer is modified, False otherwise.
    """
    if buffer is None:
        buffer = vim.current.buffer

    # The 'modified' option is a boolean (1 or 0) in Vim's buffer-local options.
    return bool(buffer.options["modified"])


def set_logging(log_file=None):
    """
    Configures logging for the plugin.

    If a log_file path is provided, it sets up a logger to write to that
    file. If log_file is None, it disables logging by adding a NullHandler.
    """
    global _LOGGER

    # Use a named logger to avoid interfering with other plugins or Vim's root logger.
    logger = logging.getLogger("vimini")
    logger.setLevel(logging.INFO)  # Set level regardless of handler

    # Clear existing handlers to prevent log duplication on re-initialization
    if logger.hasHandlers():
        logger.handlers.clear()

    # Stop messages from being passed to the root logger
    logger.propagate = False

    try:
        if log_file:
            # Expand user directory and variables
            log_file = os.path.expanduser(os.path.expandvars(log_file))

            # Ensure the directory for the log file exists.
            log_dir = os.path.dirname(os.path.realpath(log_file))
            if log_dir and not os.path.exists(log_dir):
                os.makedirs(log_dir, exist_ok=True)

            # Create a file handler to write to the log file.
            handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
            formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
            handler.setFormatter(formatter)
            logger.addHandler(handler)
        else:
            # If no log file, add a NullHandler to silence logging.
            # This is better than setting _LOGGER to None, as calls to log_info()
            # will still work without error; they just won't do anything.
            logger.addHandler(logging.NullHandler())

        _LOGGER = logger

    except Exception as e:
        # If logging setup fails for any reason, fall back to a NullHandler
        # to ensure the plugin continues to function without logging.
        if logger.hasHandlers():
            logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        _LOGGER = logger
        display_message(f"Failed to initialize log file '{log_file}': {e}", error=True)


def reserve_next_job_id(job_name="Unknown", client=None):
    """
    Reserves and returns the next available job ID.
    """
    global _JOB_COUNTER, _JOB_NAMES, _JOB_CLIENTS
    _JOB_COUNTER += 1
    _JOB_NAMES[_JOB_COUNTER] = job_name
    if client:
        _JOB_CLIENTS[_JOB_COUNTER] = client
    return _JOB_COUNTER


def start_async_job(
    client, kwargs, callbacks, job_id=None, job_name="Unknown", target_func=None
):
    """
    Starts an asynchronous job to call the Gemini API.

    Args:
        client: The genai.Client instance.
        kwargs: The keyword arguments for generate_content_stream.
        callbacks: A dict containing optional callbacks:
                   'on_chunk': func(text)
                   'on_thought': func(text)
                   'on_finish': func()
                   'on_error': func(error_message)
                   'status_message': str (optional custom status message)
        job_id (int, optional): The job ID to use. If None, a new one is reserved.
        job_name (str, optional): The name of the job. Used if job_id is None.
        target_func (callable, optional): A specific callable to run instead of
                                          client.models.generate_content_stream.
    """
    global _JOB_COUNTER, _ACTIVE_JOBS, _JOB_CLIENTS

    if job_id is None:
        # Increment Job Counter for unique ID
        job_id = reserve_next_job_id(job_name, client)
    elif client is None:
        client = _JOB_CLIENTS.get(job_id)
        if job_name != "Unknown":
            _JOB_NAMES[job_id] = job_name

    # If client is still None, attempt to get global default client
    if client is None:
        client = get_client()

    _ACTIVE_JOBS[job_id] = callbacks

    # Note: We do NOT clear _JOB_QUEUE here, to allow concurrent jobs.

    thread = threading.Thread(
        target=_job_worker, args=(client, kwargs, job_id, target_func), daemon=True
    )
    thread.start()

    # Start the timer in Vim to poll the queue
    vim.command("call ViminiInternalStartJobTimer()")


def continue_async_job(job_id, prompt, callbacks):
    """
    Continues an existing async job by sending additional prompts reusing the same client.
    """
    kwargs = create_generation_kwargs(contents=prompt)
    start_async_job(
        None, kwargs, callbacks, job_id=job_id, job_name=f"Continue: {prompt[:30]}..."
    )


def _handle_response_stream(job_id, response_stream):
    for chunk in response_stream:
        if hasattr(chunk, "candidates") and not chunk.candidates:
            continue
        # Handle cases where content is blocked or empty
        try:
            # Standard GenerateContentResponse parsing
            if hasattr(chunk, "candidates"):
                candidate = chunk.candidates[0]
                if not candidate.content or not candidate.content.parts:
                    continue
                for part in candidate.content.parts:
                    if hasattr(part, "thought_signature") and part.thought_signature:
                        continue

                    if not part.text:
                        continue

                    is_thought = hasattr(part, "thought") and part.thought
                    msg_type = "thought" if is_thought else "chunk"
                    _JOB_QUEUE.put((job_id, msg_type, part.text))
            elif hasattr(chunk, "text"):
                # Fallback for simple text chunks if structure varies
                _JOB_QUEUE.put((job_id, "chunk", chunk.text))

        except Exception:
            pass  # Skip problematic chunks


def _job_worker(client, kwargs, job_id, target_func=None):
    try:
        if target_func:
            count = 0
            while True:
                (next_count, response) = target_func(count, **kwargs)
                if next_count == 0:
                    _JOB_QUEUE.put((job_id, "error", response))
                    break
                count = next_count
                if response:
                    _handle_response_stream(job_id, response)
                time.sleep(0.2)
        else:
            response_stream = client.models.generate_content_stream(**kwargs)
            _handle_response_stream(job_id, response_stream)

        _JOB_QUEUE.put((job_id, "finish", None))

    except Exception as e:
        _JOB_QUEUE.put((job_id, "error", str(e)))


def process_queue():
    """Called by Vim timer to process updates from the thread."""
    status_update = None

    while True:
        try:
            job_id, msg_type, data = _JOB_QUEUE.get_nowait()
        except queue.Empty:
            break

        callbacks = _ACTIVE_JOBS.get(job_id)
        if not callbacks:
            # Job might have been removed or is stale
            continue

        status_message = callbacks.get("status_message", "Processing...")

        # Prepend Job ID
        display_status = f"[{job_id}] {status_message}"
        callback_status = None

        if msg_type == "chunk":
            if "on_chunk" in callbacks:
                callback_status = callbacks["on_chunk"](data)

            if callback_status and isinstance(callback_status, str):
                status_update = (f"[{job_id}] {callback_status}", False)
            else:
                status_update = (display_status, False)

        elif msg_type == "thought":
            if "on_thought" in callbacks:
                callback_status = callbacks["on_thought"](data)

            if callback_status and isinstance(callback_status, str):
                status_update = (f"[{job_id}] {callback_status}", False)
            else:
                status_update = (display_status, False)

        elif msg_type == "error":
            if "on_error" in callbacks:
                callback_status = callbacks["on_error"](data)

            if callback_status and isinstance(callback_status, str):
                status_update = (f"[{job_id}] {callback_status}", True)
            else:
                status_update = (f"[{job_id}] Error: {data}", True)

            if job_id in _ACTIVE_JOBS:
                del _ACTIVE_JOBS[job_id]
            if job_id in _JOB_NAMES:
                del _JOB_NAMES[job_id]

        elif msg_type == "finish":
            status_update = (f"[{job_id}] Finished.", False)

            if "on_finish" in callbacks:
                callback_status = callbacks["on_finish"]()

            if callback_status and isinstance(callback_status, str):
                status_update = (f"[{job_id}] {callback_status}", False)

            if job_id in _ACTIVE_JOBS:
                del _ACTIVE_JOBS[job_id]
            if job_id in _JOB_NAMES:
                del _JOB_NAMES[job_id]

    if status_update:
        display_message(status_update[0], error=status_update[1])

    # If no more active jobs, stop the timer
    if not _ACTIVE_JOBS:
        vim.command("call ViminiInternalStopJobTimer()")


def create_thoughts_buffer(job_id):
    """
    Creates a new buffer for displaying Vimini thoughts.

    Args:
        job_id (int): The unique ID of the job.

    Returns:
        int: The buffer number of the newly created buffer.
    """
    new_split()

    # Create a unique filename using the job_id.
    # We stop using time for uniqueness as requested.
    filename = f"[{job_id}] Vimini Thoughts"

    # Escape spaces for the Vim command
    safe_filename = filename.replace(" ", "\\ ")

    vim.command(f"file {safe_filename}")
    vim.command("setlocal buftype=nofile")
    vim.command("setlocal bufhidden=wipe")
    vim.command("setlocal noswapfile")
    vim.command("setlocal filetype=markdown")
    setup_highlights()
    vim.command("syntax match ViminiThinking '^T>.*'")

    return vim.current.buffer.number


def append_to_buffer(buffer_number, text):
    """Helper to append text to a buffer without switching windows if possible."""
    write_to_buffer(buffer_number, text, clear=False, append_to_last=True, redraw=False)


def append_job_summary(buffer_num, job_id, prompt, context_files):
    """
    Displays a nicely formatted summary in the specified buffer.

    Args:
        buffer_num (int): The buffer number to append to.
        job_id (str): The job ID.
        prompt (str): The user prompt.
        context_files (list): List of context file names.
    """
    summary = [f"# Request Summary (Job {job_id})", "", "## User Prompt", prompt, ""]

    if context_files:
        summary.append("## Context Files")
        summary.extend([f"- {name}" for name in context_files])
        summary.append("")

    summary.append("---")
    summary.append("")

    append_to_buffer(buffer_num, "\n".join(summary))


def show_status():
    log_info("show_status()")
    # Find buffer
    buf = None
    target_name = _STATUS_BUFFER_NAME

    # Iterate buffers to find by name
    for b in vim.buffers:
        # b.name is full path. We check basename.
        if b.name and os.path.basename(b.name) == target_name:
            buf = b
            break

    if buf:
        # Check if visible in current tab
        win_nr = int(vim.eval(f"bufwinnr({buf.number})"))
        if win_nr != -1:
            vim.command(f"{win_nr}wincmd w")
        else:
            # If hidden or in another tab, we split in current tab
            new_split()
            vim.command(f"buffer {buf.number}")
    else:
        new_split()
        safe_name = target_name.replace(" ", "\\ ")
        vim.command(f"file {safe_name}")
        vim.command("setlocal buftype=nofile")
        vim.command("setlocal bufhidden=hide")
        vim.command("setlocal noswapfile")
        vim.command("setlocal filetype=text")
        # Add autocmd to restart timer when window is re-entered
        vim.command(
            "autocmd BufWinEnter <buffer> call ViminiInternalStartStatusTimer()"
        )
        buf = vim.current.buffer

    update_status_buffer()
    vim.command("call ViminiInternalStartStatusTimer()")


def update_status_buffer():
    # Find buffer
    buf = None
    target_name = _STATUS_BUFFER_NAME
    for b in vim.buffers:
        if b.name and os.path.basename(b.name) == target_name:
            buf = b
            break

    if not buf:
        vim.command("call ViminiInternalStopStatusTimer()")
        return

    # Check visibility
    win_nr = int(vim.eval(f"bufwinnr({buf.number})"))
    if win_nr == -1:
        # If not visible in current tab, do not update, but keep timer running
        # so it updates when we switch back to the tab with status window.
        return

    from vimini.common.config import get_global_config, get_default_backend

    try:
        cfg = get_global_config()
        backend_name = _BACKEND or get_default_backend(cfg)
        b_cfg = cfg.get("backends", {}).get(backend_name, {})
        api_type = b_cfg.get("api", "genai")
        endpoint = b_cfg.get(
            "base_url",
            "https://generativelanguage.googleapis.com"
            if api_type == "genai"
            else "N/A",
        )
    except Exception:
        backend_name = _BACKEND or "Gemini"
        api_type = "genai"
        endpoint = "N/A"

    lines = [
        f"{_STATUS_BUFFER_NAME}",
        "===========================",
        f"Backend:  {backend_name} ({api_type})",
        f"Endpoint: {endpoint}",
        f"Model:    {_MODEL or 'default'}",
        "",
    ]
    if not _ACTIVE_JOBS:
        lines.append("No active jobs.")
    else:
        for job_id, callbacks in _ACTIVE_JOBS.items():
            status = callbacks.get("status_message", "Running...")
            job_name = _JOB_NAMES.get(job_id, "Unknown")
            lines.append(f"Job ID: {job_id}")
            lines.append(f"Name: {job_name}")
            lines.append(f"Status: {status}")
            lines.append("-" * 20)

    # Update content safely
    vim.command(f"call setbufvar({buf.number}, '&modifiable', 1)")
    try:
        # Replacing buffer content
        buf[:] = lines
    finally:
        vim.command(f"call setbufvar({buf.number}, '&modifiable', 0)")
