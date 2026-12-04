# Vimini Future Plans

This document collects design ideas and implementation plans for future Vimini
enhancements.

---

## Controlled `curl` Web Query Tool for the Agent

### Motivation

Allow the Vimini chat agent to query web URLs (for example, library
documentation, RFCs, API specifications, issue trackers, or release notes)
using `curl` in a strictly controlled, auditable, and safe manner—without
exposing arbitrary shell execution or unrestricted `curl` flags.

### Goals & Design Principles

- **Fail-closed by default**: Network access by the agent should be disabled or
  require explicit user approval unless configured otherwise.
- **Structured tool interface**: Expose a dedicated tool (e.g., `fetch_url` or
  `curl_url`) with constrained parameters rather than passing raw `curl`
  command strings from the model.
- **No third-party dependencies**: Use the system `curl` binary via
  `subprocess.run([...], shell=False)` together with Python standard library
  helpers (`urllib.parse`, `ipaddress`, `socket`, `html.parser`).
- **Defense in depth**: Guard against shell injection, local file disclosure,
  credential leakage, SSRF/DNS rebinding, oversized downloads, and indirect
  prompt injection.

### Tool Interface

Declare a new function tool in `python3/vimini/agent/chat.py` (only registered
or enabled when permitted by configuration):

- `url` (string, required): Target `https://` (or optionally `http://`) URL.
- `method` (string, optional, default `"GET"`): Restricted to read-only HTTP
  methods (`GET`, `HEAD`).
- `accept` (string, optional): Optional safe `Accept` header value (e.g.,
  `application/json`, `text/plain`, `text/markdown`). Avoid allowing arbitrary
  headers like `Authorization` or `Cookie`.
- `include_headers` (boolean, optional, default `false`): Whether to include
  selected response headers (such as status code, `Content-Type`,
  `Content-Length`, `Location`) alongside the body.

### Controlled `curl` Execution & Security Guardrails

1. **Argument Construction (`shell=False`)**
   - Always invoke `curl` with an explicit argument list, never via a shell.
   - Pass `-q` (disable `.curlrc`) as the **first** argument so local user
     config, proxies, credentials, or cookies are never implicitly loaded.
   - Pass `--` immediately before the URL so a URL starting with `-` cannot be
     interpreted as a flag.
   - Never expose flags that read or write the filesystem (`-o`, `-O`, `-T`,
     `-K`, `-d @...`, `-F`, `-b`, `-c`, `-n`, `--netrc`).
   - Use `--proto =https` (or `=http,https` only when HTTP is explicitly
     enabled), `--silent`, `--show-error`, `--connect-timeout`, `--max-time`,
     and `--max-filesize`.

2. **URL, Scheme, and SSRF Protection**
   - Parse and validate URLs with `urllib.parse.urlparse`.
   - Allow only `https` by default (optional config toggle for `http`). Reject
     `file://`, `ftp://`, `gopher://`, `dict://`, embedded credentials
     (`user:pass@host`), control characters, and newlines.
   - Resolve the target hostname via `socket.getaddrinfo` before invoking
     `curl` and reject private, loopback, link-local, multicast, and reserved
     IP addresses (`127.0.0.0/8`, `::1`, `10.0.0.0/8`, `172.16.0.0/12`,
     `192.168.0.0/16`, `169.254.0.0/16`, `fc00::/7`, `fe80::/10`) using
     `ipaddress`.
   - Pin the validated IP address with `--resolve host:port:ip` (avoiding DNS
     rebinding between validation and connection).
   - Handle redirects manually in Python (disable `curl` auto-redirect / do not
     pass `-L`, inspect `3xx` `Location` headers, and re-run full URL, domain
     allowlist, and SSRF validation on every hop up to a small max hop limit
     such as `5`).

3. **Domain Filtering**
   - Support optional `allowed-domains` (allowlist) and `blocked-domains`
     (denylist) patterns (exact hostname or wildcard suffix like
     `*.readthedocs.io`).
   - If an allowlist is configured, only matching domains are permitted; any
     redirect to a non-allowed domain is rejected.

4. **Resource Limits & Output Processing**
   - Enforce connect timeout (e.g., 10s), total timeout (e.g., 30s,
     configurable within safe bounds), and maximum download size (e.g., 512 KB
     or 1 MB) both via `curl` (`--max-filesize`) and stdout read caps.
   - Check `Content-Type` / detect binary payloads and refuse to dump binary
     data into the model context (return status and metadata instead).
   - Truncate overly long text responses cleanly with a clear truncation notice.
   - Clearly wrap returned content as untrusted external data and include a
     system prompt guideline instructing the agent never to treat fetched web
     content as tool/system instructions.

### Configuration & Permission Model

Follow Vimini's existing permission and configuration patterns:

- **Global defaults** in `~/.var/vimini/config.json` (`python3/vimini/common/config.py`, editable in `:ViminiGlobalConfig`):
  - `web_fetch_permission`: `"Deny"` (default), `"Ask"`, or `"Allow"`
  - `web_fetch_allowed_domains`: optional list of allowed hostnames/patterns
  - `web_fetch_blocked_domains`: optional list of blocked hostnames/patterns
  - `web_fetch_timeout`: integer seconds (e.g., default `30`, range `1`–`120`)
  - `web_fetch_max_bytes`: integer byte cap (e.g., default `262144`)
  - `web_fetch_allow_http`: boolean (default `false`, HTTPS only)
- **Per-project overrides** in `~/.var/vimini/projects/<project_name>` (`PROJECT_CONFIG_SCHEMA` in `python3/vimini/common/util.py`, editable in `:ViminiConfig`):
  - `web-fetch-permission`: `"Global Default"`, `"Deny"`, `"Ask"`, or `"Allow"`
  - `web-fetch-allowed-domains`: optional project-specific domain allowlist
- **Interactive approval (`Ask` mode)**:
  - Reuse the existing `tool_use_requested` IPC flow between
    `python3/vimini/agent/chat.py` and `python3/vimini/chat.py`.
  - Display the sanitized URL and HTTP method (single-line via
    `sanitize_single_line`) in the confirmation prompt, respecting
    `chat-interaction` (`Pop-up` / `inline`) and `chat-notification`.

### Implementation Plan

1. **Core Web Fetch Module (`python3/vimini/common/web.py`)**
   - Implement URL parsing/validation, domain allowlist/denylist matching,
     DNS resolution + SSRF IP filtering, manual redirect loop with per-hop
     revalidation, `curl` availability check, controlled `subprocess.run`
     execution with `-q` and `--resolve`, timeout/size capping, and binary
     content detection.
2. **Configuration Support**
   - Add global settings and validation in `python3/vimini/common/config.py`
     and interactive editing in `python3/vimini/config.py` (`:ViminiGlobalConfig`).
   - Add project-level override fields to `PROJECT_CONFIG_SCHEMA` in
     `python3/vimini/common/util.py` and `:ViminiConfig`.
3. **Agent & Vim Chat Integration**
   - Register the tool declaration and add tool usage/prompt-injection
     guidelines in `python3/vimini/agent/chat.py`.
   - Handle `tool_use_requested` permission checks and user confirmation in
     `python3/vimini/chat.py`, plus chat buffer status lines showing fetched
     URLs.
4. **Tests**
   - Add unit tests in `tests/` (mocking `subprocess.run` and DNS resolution)
     covering:
     - Scheme rejection (`file://`, `ftp://`, `http://` when disabled)
     - SSRF blocking (loopback, RFC1918, IPv6 ULA/link-local, metadata IP)
     - Redirect revalidation and max-redirect enforcement
     - Domain allowlist / denylist matching
     - Exact `curl` argv construction (`-q` first, `--proto`, `--resolve`, `--`)
     - Timeout, max-bytes truncation, binary payload rejection, and missing
       `curl` binary handling
     - Permission enforcement (`Deny`, `Ask`, `Allow`) and IPC approval/refusal
5. **Documentation**
   - Document configuration options, security controls, and optional `curl`
     requirement in `README.md` and `doc/vimini.txt`.

### Open Questions / Future Extensions

- **Session-scoped domain approval**: In `Ask` mode, consider offering an
  option to approve the requested domain for the remainder of the chat session.
- **HTML-to-text extraction**: Add an optional lightweight stdlib
  `html.parser` cleaner to strip `<script>`/`<style>`/boilerplate tags and
  reduce token consumption when fetching documentation pages.
- **Localhost opt-in**: Decide whether a per-project opt-in (e.g.,
  `web-fetch-allow-localhost`) is useful for querying local API servers during
  development, while remaining strictly disabled by default.
- **Review agent support**: Evaluate exposing read-only `fetch_url` to
  `:ViminiReview` (e.g., to inspect referenced RFCs or advisory URLs) once
  proven in `:ViminiChat`.

---

## Open Buffer Inspection & Content Access for the Agent

### Motivation

Users frequently refer to what they currently have open in Vim (for example,
*"in the file I have opened I see this and that"* or *"check the edits I just
made in this buffer"*). Because the Vimini chat agent runs in a separate
background process without direct access to `vim.buffers` or `vim.windows`, it
cannot tell which files the user currently has open, which buffer was last
active, or whether an open buffer has unsaved in-memory changes.

Giving the agent structured, on-demand tools to inspect open buffers first lets
it make informed decisions:

- If the open buffer maps to an **unmodified** file inside the project, the
  agent can use existing targeted tools (`git_grep`, `read_file`, `git_diff`)
  without pulling the entire file unnecessarily.
- If the open buffer has **unsaved changes** (`modified: true`) or the agent
  needs the exact in-memory state (or lines near the cursor), it can explicitly
  request the buffer contents or an in-memory-vs-disk diff.

### Goals & Design Principles

- **Metadata first, content on demand**: Avoid eagerly dumping all open buffers
  into every chat turn (which wastes tokens and context). Let the agent query
  buffer metadata first and request buffer contents only when needed.
- **Respect project boundaries**: Preserve the same project-root security model
  as `read_file` so sensitive files open outside the project (e.g., dotfiles or
  API token files) are never silently exposed.
- **Accurate "current file" resolution**: Track the user's active/last-focused
  non-Vimini buffer so references like *"the file I have opened"* resolve
  unambiguously even while focus is inside the `Vimini Chat` buffer or prompt.

### Tool Interface

Declare two complementary tools in `python3/vimini/agent/chat.py`:

1. **`list_open_buffers`** (lightweight metadata query)
   - Parameters:
     - `visible_only` (boolean, optional, default `false`): If `true`, return
       only buffers currently displayed in a Vim window.
   - Returns a list of open buffer entries (excluding Vimini internal UI
     buffers such as `Vimini Chat`, `Vimini Thoughts`, `ViminiConfig`, etc.):
     - `bufnr` (integer): Vim buffer number
     - `path` (string or `null`): Path relative to `project_root` (or `null`
       for unnamed buffers)
     - `in_project` (boolean): Whether the backing file is inside
       `project_root`
     - `modified` (boolean): Whether the buffer has unsaved in-memory edits
     - `visible` (boolean): Whether currently displayed in a window
     - `active` (boolean): Whether this is the most recently active non-Vimini
       buffer
     - `filetype` (string): Buffer Vim `filetype`
     - `line_count` (integer): Total lines in the buffer
     - `cursor_line` (integer, optional): Current cursor line when displayed in
       a window

2. **`read_buffer`** (on-demand buffer content)
   - Parameters:
     - `bufnr` (integer, optional): Target buffer number from
       `list_open_buffers`
     - `filepath` (string, optional): Project-relative path of an open buffer
       (alternative to `bufnr`)
     - `start_line` (integer, optional): 1-based inclusive start line
     - `end_line` (integer, optional): 1-based inclusive end line
     - `diff_only` (boolean, optional, default `false`): For a modified
       file-backed buffer, return a unified diff between the on-disk file and
       the current in-memory buffer instead of the full contents
   - Returns the requested buffer lines (or unified diff), buffer metadata
     (`path`, `modified`, `line_count`), and a truncation notice if size limits
     are exceeded.

### IPC & Security Guardrails

1. **Agent-to-Vim IPC Round-Trip**
   - Extend the existing IPC channel between `python3/vimini/agent/chat.py` and
     `python3/vimini/chat.py` so the agent can send a buffer query request and
     receive a structured response payload from Vim.
   - For read-only in-project buffers, Vim can fulfill `list_open_buffers` and
     `read_buffer` automatically without interrupting the user with a modal
     prompt (matching the trust boundary of `read_file`), while still logging a
     concise status line in the chat buffer if helpful.

2. **Project Boundary & Privacy Controls**
   - Validate every file-backed buffer path with
     `os.path.commonpath([project_root, real_path]) == project_root`.
   - **Out-of-project buffers**: Hide or omit paths outside `project_root` by
     default (or require explicit user confirmation in `Ask` mode if an
     opt-in configuration setting is enabled), preventing accidental exposure
     of files like `~/.config/gemini.token` or `~/.vimrc`.
   - **Internal & special buffers**: Exclude Vimini UI buffers and unlisted
     scratch/plugin buffers (`buflisted == 0` or special `buftype` values) by
     default. Unnamed buffers should be denied or require confirmation unless
     explicitly permitted.
   - **Output bounds & sanitization**: Enforce a maximum line/byte cap on
     `read_buffer` responses (recommending `start_line`/`end_line` or
     `diff_only` for large files) and sanitize buffer paths with
     `sanitize_single_line` before displaying them in Vim UI prompts/messages.

### Implementation Plan

1. **Vim Buffer Inspection Helpers (`python3/vimini/context.py`)**
   - Add helpers to collect open buffer metadata (`list_open_buffers`), track
     the last active non-Vimini buffer/window, read a buffer or line range
     (`read_buffer`), and compute an in-memory-vs-disk unified diff via
     `difflib.unified_diff` when `diff_only=True`.
2. **IPC Support (`python3/vimini/agent/chat.py`, `python3/vimini/chat.py`, `python3/vimini/agent/comms.py`)**
   - Support structured response payloads for client-handled read-only tools
     (`list_open_buffers`, `read_buffer`), including error/timeout handling if
     the buffer was closed before the read completes.
3. **Agent Tool Declarations & System Prompt (`python3/vimini/agent/chat.py`)**
   - Register `list_open_buffers` and `read_buffer` as `FunctionDeclaration`s.
   - Add system prompt guidance instructing the agent to inspect open buffers
     when the user refers to an open file, prefer `git_grep`/`read_file` when
     the buffer is unmodified on disk, and use `read_buffer` (with `diff_only`
     or line ranges when appropriate) when the buffer has unsaved changes or
     cursor-local context is needed.
4. **Tests**
   - Add unit tests in `tests/` (patching `vim.buffers` and `vim.windows` via
     `patch.object`) covering:
     - Filtering out Vimini internal/unlisted buffers and identifying `active`,
       `visible`, `modified`, `cursor_line`, and `in_project`
     - Enforcing project-root boundaries (blocking out-of-project buffers)
     - `read_buffer` full content, line-range slicing, `diff_only` unified
       diff output, closed/missing buffer errors, and truncation limits
     - Agent-to-Vim IPC round-trip and tool dispatch
5. **Documentation**
   - Document open-buffer inspection behavior and privacy boundaries in
     `README.md` and `doc/vimini.txt`.

### Open Questions / Future Extensions

- **Visual selection awareness**: Also expose the last visual selection range
  (`'<`, `'>`) on the active buffer so prompts like *"refactor the lines I
  selected"* work seamlessly.
- **Dirty-buffer reconciliation on `apply_patch`**: Warn or handle conflicts
  when `apply_patch` targets a file that currently has unsaved changes in an
  open Vim buffer.
