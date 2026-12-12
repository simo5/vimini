# Vimini Future Plans

This document collects design ideas and implementation plans for future Vimini
enhancements.

---

## Controlled Web Query Tool for the Agent [Implemented]

**Status:** Implemented — core web fetch module, global and per-project
configuration, chat agent integration, unit tests, and documentation are
complete. See *Open Questions / Future Extensions* for optional follow-ups.

### Motivation

Allow the Vimini chat agent to query web URLs (for example, library
documentation, RFCs, API specifications, issue trackers, or release notes)
using Python's `requests` module in a strictly controlled, auditable, and safe
manner—without exposing arbitrary shell execution or spawning external `curl`
subprocesses.

### Goals & Design Principles

- **Fail-closed by default**: Per-project web query permission defaults to
  `"Disabled"` so network access by the agent is completely off unless
  explicitly enabled for a project (`"Ask"` or `"Allow"`).
- **Structured tool interface**: Expose a dedicated `fetch_url` tool with
  constrained parameters rather than arbitrary command strings or headers.
- **Pure Python HTTP via `requests`**: Use Python's `requests` module (gracefully
  handling absence if not installed) together with Python standard library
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

### Controlled `requests` Execution & Security Guardrails

1. **Isolated `requests.Session` Configuration**
   - Always execute requests in Python using a fresh `requests.Session()`—never
     invoke a shell or external binary.
   - Set `session.trust_env = False` so local `.netrc` credentials, environment
     proxies (`HTTP_PROXY`/`HTTPS_PROXY`), and implicit CA/auth settings are
     never implicitly loaded.
   - Clear cookies before and between requests and never persist cookies across
     calls.
   - Enforce TLS certificate verification (`verify=True`), disable automatic
     redirects (`allow_redirects=False`), stream responses (`stream=True`), and
     pass explicit `(connect_timeout, read_timeout)` tuples.
   - Validate the optional `Accept` header (rejecting control characters,
     CR/LF, and overly long values) and never allow arbitrary headers such as
     `Authorization` or `Cookie`.

2. **URL, Scheme, and SSRF Protection (with IP Pinning)**
   - Parse and validate URLs with `urllib.parse.urlparse`.
   - Allow only `https` by default (optional config toggle for `http`). Reject
     `file://`, `ftp://`, `gopher://`, `dict://`, embedded credentials
     (`user:pass@host`), control characters, and newlines.
   - Resolve the target hostname via `socket.getaddrinfo` before sending the
     request and reject any private, loopback, link-local, multicast, reserved,
     unspecified, or non-global IP addresses (`127.0.0.0/8`, `::1`,
     `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`,
     `fc00::/7`, `fe80::/10`, IPv4-mapped IPv6 addresses) using `ipaddress`.
   - Pin the validated IP address in a custom `requests.adapters.HTTPAdapter`
     / `urllib3` connection subclass (overriding `_dns_host`) while preserving
     the original hostname for the HTTP `Host` header, TLS SNI, and certificate
     verification (avoiding DNS rebinding between validation and connection).
   - Handle redirects manually in Python (`allow_redirects=False`, inspect `3xx`
     `Location` headers, resolve relative URLs, and re-run full URL, domain
     allowlist/denylist, and SSRF validation on every hop up to a max hop limit
     such as `5`).

3. **Domain Filtering**
   - Support optional `allowed-domains` (allowlist) and `blocked-domains`
     (denylist) patterns (exact hostname or wildcard suffix like
     `*.readthedocs.io`).
   - If an allowlist is configured, only matching domains are permitted; any
     redirect to a non-allowed domain is rejected.

4. **Resource Limits & Output Processing**
   - Enforce connect timeout (e.g., 10s), total timeout (e.g., 30s,
     configurable within safe bounds), and maximum download size (e.g., 256 KB
     default, configurable up to 2 MB) by inspecting `Content-Length` and
     reading streamed response chunks up to the cap before closing the stream.
   - Check `Content-Type` / detect binary payloads and refuse to dump binary
     data into the model context (return status and metadata instead).
   - Truncate overly long text responses cleanly with a clear truncation notice.
   - Clearly wrap returned content as untrusted external data and include a
     system prompt guideline instructing the agent never to treat fetched web
     content as tool/system instructions.

### Configuration & Permission Model

Follow Vimini's existing permission and configuration patterns:

- **Per-project control & overrides** in `~/.var/vimini/projects/<project_name>` (`PROJECT_CONFIG_SCHEMA` in `python3/vimini/common/util.py`, editable in `:ViminiConfig`):
  - `web-fetch-permission`: `"Disabled"` (default), `"Ask"`, or `"Allow"`
  - `web-fetch-allowed-domains`: optional project-specific domain allowlist
- **Global defaults** in `~/.var/vimini/config.json` (`python3/vimini/common/config.py`, editable in `:ViminiGlobalConfig`):
  - `web_fetch_allowed_domains`: optional list of allowed hostnames/patterns
  - `web_fetch_blocked_domains`: optional list of blocked hostnames/patterns
  - `web_fetch_timeout`: integer seconds (e.g., default `30`, range `1`–`120`)
  - `web_fetch_max_bytes`: integer byte cap (e.g., default `262144`)
  - `web_fetch_allow_http`: boolean (default `false`, HTTPS only)
- **Interactive approval (`Ask` mode)**:
  - Reuse the existing `tool_use_requested` IPC flow between
    `python3/vimini/agent/chat.py` and `python3/vimini/chat.py`.
  - Display the sanitized URL and HTTP method (single-line via
    `sanitize_single_line`) in the confirmation prompt, respecting
    `chat-interaction` (`Pop-up` / `inline`) and `chat-notification`.

### Implementation Plan

- [x] **1. Core Web Fetch Module (`python3/vimini/common/web.py`)**
  - Implement URL parsing/validation, domain allowlist/denylist matching,
    DNS resolution + SSRF IP filtering, manual redirect loop with per-hop
    revalidation, `requests` availability check, isolated `requests.Session`
    (`trust_env=False`, `allow_redirects=False`, `stream=True`) with pinned-IP
    `HTTPAdapter`, timeout/size capping, and binary content detection.
- [x] **2. Configuration Support**
  - Add global settings and validation in `python3/vimini/common/config.py`
    and interactive editing in `python3/vimini/config.py` (`:ViminiGlobalConfig`).
  - Add project-level override fields to `PROJECT_CONFIG_SCHEMA` in
    `python3/vimini/common/util.py` and `:ViminiConfig`.
- [x] **3. Agent & Vim Chat Integration**
  - Register the tool declaration and add tool usage/prompt-injection
    guidelines in `python3/vimini/agent/chat.py`.
  - Handle `tool_use_requested` permission checks and user confirmation in
    `python3/vimini/chat.py`, plus chat buffer status lines showing fetched
    URLs.
- [x] **4. Tests**
  - Add unit tests in `tests/` (mocking `requests.Session` and DNS
    resolution) covering:
    - [x] Scheme rejection (`file://`, `ftp://`, `http://` when disabled)
    - [x] SSRF blocking (loopback, RFC1918, IPv6 ULA/link-local, metadata IP)
    - [x] Redirect revalidation and max-redirect enforcement
    - [x] Domain allowlist / denylist matching
    - [x] Isolated `requests.Session` configuration (`trust_env=False`,
      `allow_redirects=False`, `verify=True`, IP pinning adapter)
    - [x] Timeout, max-bytes truncation, binary payload rejection, and missing
      `requests` module handling
    - [x] Permission enforcement (`Disabled`, `Ask`, `Allow`) and IPC approval/refusal
- [x] **5. Documentation**
  - Document configuration options, security controls, and optional `requests`
    Python package requirement in `README.md` and `doc/vimini.txt`.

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

**Status:** Planned.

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

- [ ] **1. Vim Buffer Inspection Helpers (`python3/vimini/context.py`)**
  - Add helpers to collect open buffer metadata (`list_open_buffers`), track
    the last active non-Vimini buffer/window, read a buffer or line range
    (`read_buffer`), and compute an in-memory-vs-disk unified diff via
    `difflib.unified_diff` when `diff_only=True`.
- [ ] **2. IPC Support (`python3/vimini/agent/chat.py`, `python3/vimini/chat.py`, `python3/vimini/agent/comms.py`)**
  - Support structured response payloads for client-handled read-only tools
    (`list_open_buffers`, `read_buffer`), including error/timeout handling if
    the buffer was closed before the read completes.
- [ ] **3. Agent Tool Declarations & System Prompt (`python3/vimini/agent/chat.py`)**
  - Register `list_open_buffers` and `read_buffer` as `FunctionDeclaration`s.
  - Add system prompt guidance instructing the agent to inspect open buffers
    when the user refers to an open file, prefer `git_grep`/`read_file` when
    the buffer is unmodified on disk, and use `read_buffer` (with `diff_only`
    or line ranges when appropriate) when the buffer has unsaved changes or
    cursor-local context is needed.
- [ ] **4. Tests**
  - Add unit tests in `tests/` (patching `vim.buffers` and `vim.windows` via
    `patch.object`) covering:
    - Filtering out Vimini internal/unlisted buffers and identifying `active`,
      `visible`, `modified`, `cursor_line`, and `in_project`
    - Enforcing project-root boundaries (blocking out-of-project buffers)
    - `read_buffer` full content, line-range slicing, `diff_only` unified
      diff output, closed/missing buffer errors, and truncation limits
    - Agent-to-Vim IPC round-trip and tool dispatch
- [ ] **5. Documentation**
  - Document open-buffer inspection behavior and privacy boundaries in
    `README.md` and `doc/vimini.txt`.

### Open Questions / Future Extensions

- **Visual selection awareness**: Also expose the last visual selection range
  (`'<`, `'>`) on the active buffer so prompts like *"refactor the lines I
  selected"* work seamlessly.
- **Dirty-buffer reconciliation on `apply_patch`**: Warn or handle conflicts
  when `apply_patch` targets a file that currently has unsaved changes in an
  open Vim buffer.

---

## Conversation Compaction & Token/Cache Management [Partially Implemented]

**Status:** Partially implemented — per-turn token and cache telemetry across
all three backends (with local character-heuristic fallback and `:ViminiStatus`
reporting) is implemented; conversation compaction (`/compact`),
auto-compaction, and companion caching/tool-output optimizations remain planned.

### Motivation

In multi-turn `:ViminiChat` sessions, every user message and every tool-call
round-trip resends the full system instruction, tool declarations, and
accumulated conversation history (including full `read_file` contents, diffs,
and `test_code`/`build_code` outputs). Over a long session, input token usage
grows quadratically across turns, increasing API costs and latency and
eventually risking context-window overflow.

Adding token/cache usage tracking together with manual and automatic
conversation compaction lets users sustain long coding sessions while keeping
input token counts bounded and preserving prompt-cache efficiency.

### Goals & Design Principles

- **Cache-aware checkpointing**: Prompt caching relies on an immutable prefix.
  Never mutate or prune older messages on every single turn (which busts the
  prefix cache on every request). Keep conversation history append-only between
  discrete compaction checkpoints so prefix caches stay warm.
- **Zero extra API calls for tracking**: Read exact token and cache metrics
  directly from the streaming responses already returned by each backend rather
  than issuing extra token-counting requests on every turn.
- **Protocol safety across backends**: Never split an assistant tool call
  (`function_call` / `tool_use` / `tool_calls`) from its corresponding tool
  response. Always compact at a clean turn boundary and discard stale
  provider-specific metadata (such as Anthropic `thinking` signatures or
  Gemini/Proxy `thought_signature` fields) when seeding a fresh compacted
  history.
- **Transparent UX**: Let the user trigger compaction explicitly via `/compact`
  (with optional focus instructions), optionally auto-compact at a configured
  token threshold, and clearly display before/after token savings in the chat
  buffer.

### Token Usage & Cache Telemetry [Implemented]

Extend `StreamChunk` (`python3/vimini/common/backends/base.py`) and backend
streaming loops to capture per-turn usage metadata from existing responses:

- [x] **Gemini (`python3/vimini/common/backends/genai_backend.py`)**: Read
  `chunk.usage_metadata` from the final streamed chunk
  (`prompt_token_count`, `cached_content_token_count`,
  `candidates_token_count`, `thoughts_token_count`).
- [x] **Anthropic (`python3/vimini/common/backends/anthropic_backend.py`)**: Read
  `message.usage` from SSE `message_start` (`input_tokens`,
  `cache_creation_input_tokens`, `cache_read_input_tokens`) and
  `usage.output_tokens` from `message_delta`.
- [x] **Proxy / OpenAI (`python3/vimini/common/backends/proxy_backend.py`)**: Add
  `"stream_options": {"include_usage": True}` to streaming `/chat/completions`
  requests (with graceful fallback if an upstream proxy rejects or omits it)
  and read `usage` (`prompt_tokens`, `completion_tokens`,
  `prompt_tokens_details.cached_tokens`) from the final chunk.
- **Fallback estimation** *(partially implemented)*:
  - [x] Lightweight local character heuristic (`len(text) // 4`) when a
    backend/proxy omits usage metadata.
  - [ ] Optional provider count APIs (`client.models.count_tokens` for Gemini,
    `POST /v1/messages/count_tokens` for Anthropic).

### Two-Layer Compaction Design

1. **Layer 1: Deterministic Pruning (0 API calls, applied at compaction time)**
   - Replace superseded `read_file` results (files later patched or re-read)
     with a short placeholder referencing the file path.
   - Collapse large older `test_code`, `build_code`, `git_diff`, and
     `git_grep` tool outputs beyond the most recent turns into concise stubs
     (command/exit status + truncated head/tail).

2. **Layer 2: LLM Summarization Compaction (1 API call)**
   - **Trigger conditions**:
     - Manual: User runs `/compact [optional focus instructions]` in the chat
       buffer.
     - Automatic (optional, configurable): Triggered between user turns when
       `last_prompt_tokens` exceeds a configured threshold (e.g., 70–80% of a
       token budget).
   - **Safe cut boundary**: Split only at a completed turn boundary (after an
     assistant text response with no pending tool calls), or compact the entire
     history up to the current idle point while optionally retaining the last
     1–2 clean turns verbatim.
   - **Summarization API call** (two supported modes):
     - *Cache-warm mode (preferred when prompt caching is active)*: Call the
       provider generate endpoint with the exact same `system_instruction`,
       `tools`, and existing `history` prefix plus a final user summarization
       prompt so the prefix is served from cache at the discounted rate:
       - Gemini: `client.models.generate_content(model=..., contents=history + [summary_prompt], config=same_config)`
       - Anthropic: `POST /v1/messages` with the same `system`, `tools`, and
         `messages + [{"role": "user", "content": summary_prompt}]`
       - Proxy: `POST /v1/chat/completions` with the same `tools` and
         `messages + [{"role": "user", "content": summary_prompt}]`
     - *Out-of-band cheap-model mode (fallback when cache is cold/unavailable)*:
       Apply Layer 1 deterministic pruning, flatten older turns to a text
       transcript, and run a standalone `client.generate_content(...)` call
       (no tools, optionally using a faster/cheaper model).
   - **Structured summary format**: Prompt the model (without invoking tools)
     to produce a concise handoff covering:
     - Goal and user requirements/constraints
     - Key files inspected (paths and findings, not raw code dumps)
     - Changes already made (edited/created files and commits)
     - Verification state (builds/tests run, pass/fail status, open errors)
     - Pending tasks and next steps

3. **Session History Reset (Local state update, 0 API calls)**
   - Seed the compacted session with a synthetic handoff pair:
     - `user`: `"Here is a summary of our conversation so far...\n\n<summary>"`
     - `assistant`/`model`: `"Understood. I have the context from our previous conversation and am ready to continue."`
     - *(Optional)* Retained trailing verbatim turns.
   - Backend application:
     - **`GenAIChatSession`**: Recreate the local SDK chat via
       `client.chats.create(model=model, config=config, history=compacted_history)`
       (no network call until the next user turn).
     - **`AnthropicChatSession`**: Replace `self.messages` with the compacted
       messages (also dropping old `thinking` / `redacted_thinking` blocks).
     - **`ProxyChatSession`**: Reset `self.messages` to `[system_msg] + compacted_messages`
       (also dropping old tool `thought_signature` metadata).

### Configuration & User Interface

- **Chat command**: Support `/compact [instructions]` in
  `python3/vimini/chat.py` (following the existing `/commit` command pattern),
  sending a `compact` parameter/action over the chat IPC session and printing a
  status notice (e.g., `[Compacted conversation: 84,200 -> 4,100 tokens]`).
- **Configuration options** (global defaults in
  `python3/vimini/common/config.py`, optional per-project overrides in
  `PROJECT_CONFIG_SCHEMA`):
  - `auto_compact_threshold`: integer token count (or `0` / disabled by
    default) to trigger automatic compaction between turns.
  - `compact_model`: optional lighter model name for out-of-band summarization.
  - `show_token_usage`: boolean to log or display per-turn input/cached/output
    token summaries in the chat buffer/status.

### Companion Token & Caching Improvements

Compaction delivers maximum savings when paired with related prompt-caching and
tool-output improvements across the codebase:

- **Explicit prompt caching**: Add `cache_control: {"type": "ephemeral"}`
  breakpoints in `AnthropicChatSession` (`system`, `tools`, and latest history
  turn) and evaluate optional Gemini `cached_content` support for long sessions
  and uploaded `CodeSession` contexts.
- **Prefix stability**: Order static instructions and `*uploaded_files` *before*
  the dynamic user prompt in `python3/vimini/agent/code.py`, and move static
  instructions into `system_instruction` (with the timestamp at the end) in
  `python3/vimini/agent/review.py`.
- **Bounded tool outputs**: Add optional `start_line`/`end_line` parameters and
  size caps to `read_file` (`python3/vimini/common/util.py`), and truncate
  excessive `test_code`/`build_code` output in `execute_project_tool()`
  (`python3/vimini/agent/chat.py`).

### Implementation Plan

- [ ] **1. Usage Metadata Support (`base.py`, `genai_backend.py`, `anthropic_backend.py`, `proxy_backend.py`)** *(partially implemented)*
  - [x] Add optional `usage` dataclass/dict support to `StreamChunk` and
    capture provider token + cache counts on every chat turn.
  - [ ] Add a `compact_history(...)` or `reset_history(messages)` method on
    `BaseChatSession` implemented by all three backends.
- [ ] **2. Compaction Engine (`python3/vimini/agent/chat.py` / new helper module)**
  - Implement clean turn-boundary detection, Layer 1 deterministic pruning,
    Layer 2 summarization prompt + API dispatch (cache-warm and out-of-band
    modes), and session history replacement.
  - Enforce auto-compact checks between turns when configured.
- [ ] **3. Vim Chat Integration (`python3/vimini/chat.py`)**
  - Parse `/compact [optional instructions]` in chat input, dispatch to
    `ChatSession`, and display compaction progress and before/after token
    counts in the chat buffer.
- [ ] **4. Tests** *(partially implemented)*
  - Add unit tests in `tests/` covering:
    - [x] Usage metadata extraction across Gemini, Anthropic, and Proxy streams
    - [ ] Safe turn-boundary splitting (never stranding `tool_use` / `tool_result`)
    - [ ] Layer 1 pruning of superseded `read_file` and oversized tool outputs
    - [ ] `/compact` IPC flow, summary generation, and local session reset for all
      three backends
    - [ ] Auto-compaction threshold triggering and error recovery (preserving
      existing history if the summarization call fails)
- [ ] **5. Documentation** *(partially implemented)*
  - [x] Document token usage reporting (`:ViminiStatus`) in `README.md` and
    `doc/vimini.txt`.
  - [ ] Document `/compact` and compaction configuration options in `README.md`
    and `doc/vimini.txt`.

### Open Questions / Future Extensions

- **Retaining recent turns vs. full summary**: Decide whether `/compact` should
  keep the last 1–2 user/assistant turns verbatim by default or summarize the
  entire conversation into a single handoff block.
- **Inspecting the summary**: Consider letting users view or edit the generated
  compaction summary (e.g., in a scratch buffer or folded section in chat) so
  important nuance is never silently dropped.
- **Targeted edit tool**: Pair compaction with a search-and-replace edit tool
  (in addition to full-file `apply_patch`) to avoid storing repeated full-file
  copies inside assistant `tool_use` history.

---

## Optional Stateful Server-Side Chat Sessions [Implemented]

**Status:** Implemented — global and per-backend configuration, OpenAI Responses
API, Gemini Interactions API, Anthropic Message Threads, `:ViminiStatus`
telemetry, unit tests, and documentation are complete. See *Open Questions /
Future Extensions* for optional follow-ups.

### Motivation

Vimini's multi-turn chat sessions (`:ViminiChat` and `:ViminiReview`) currently
maintain conversation history purely client-side and communicate with stateless
HTTP endpoints (`/chat/completions`, `/messages`, and `generateContent`). On
every user turn and every tool-call round-trip, the agent process serializes
and re-uploads the full accumulated conversation history.

When a provider offers a stateful server-side conversation API (such as
OpenAI's Responses API with `previous_response_id`, Google's Gemini
Interactions API with `previous_interaction_id`, or Anthropic's Message Threads
beta on `/v1/messages` with `previous_message_id`), sending only the new turn
or tool-output delta reduces request payload size, simplifies tool-call chaining,
and lets the server manage turn state while preserving automatic fallback to
stateless endpoints for proxies and providers that do not support stateful
sessions.

### Goals & Design Principles

- **Enabled by default, easy to opt out**: Add a global `use_stateful_api`
  boolean option in `~/.var/vimini/config.json` defaulting to `true` (so users
  with Zero Data Retention or privacy requirements can disable server-side
  storage globally, with optional per-backend overrides).
- **Transparent capability detection & fallback**: Never break existing
  OpenAI-compatible proxies (Ollama, vLLM, LiteLLM, custom gateways) or older
  SDKs. Probe lazily on turn 1 and silently fall back to stateless endpoints
  with sticky caching when unsupported.
- **Shadow local history for resilience and telemetry**: Mirror turns locally
  even while running statefully so `:ViminiStatus` history metrics remain
  accurate, mid-session expired server IDs can recover by replaying statelessly,
  and future `/compact` flows can start a fresh server chain cleanly.
- **Scope to multi-turn chat**: Apply stateful APIs to `create_chat()` sessions
  (`:ViminiChat`, `:ViminiReview`); keep one-shot calls (`commit`, `code`)
  stateless.

### Configuration & UI

- **Global configuration (`python3/vimini/common/config.py`)**:
  - `DEFAULT_USE_STATEFUL_API = True`
  - `use_stateful_api` top-level boolean in `~/.var/vimini/config.json`
    (normalized via `normalize_use_stateful_api()`, accessed via
    `get_global_use_stateful_api()`, validated in `validate_global_config()`,
    included in `create_default_global_config()`).
  - Optional per-backend `use_stateful_api` override inside `backends.<name>`
    taking precedence over the global default when explicitly specified.
- **Guided editor (`:ViminiGlobalConfig` in `python3/vimini/config.py`)**:
  - Display `use_stateful_api = On (default)` / `On` / `Off` with a clear note
    that stateful server APIs store conversation state on provider servers when
    supported.
  - Toggle via `<Enter>` and reset to default (`On`) via `d`.
- **Backend factory (`python3/vimini/common/backends/__init__.py`)**:
  - Resolve effective `use_stateful_api` in `get_backend()` and pass it to
    `ProxyBackend`, `GenAIBackend`, and `AnthropicBackend`.

### Backend-by-Backend Design

1. **`openai` / `ProxyBackend` (`python3/vimini/common/backends/proxy_backend.py`) — OpenAI Responses API (`/v1/responses`)**
   - **Turn 1**: `POST /responses` with `model`, `instructions` (from
     `system_instruction`), `tools` (flat function tool format via
     `convert_tools_to_openai_responses()`), `input`, `store: true`, and
     `stream: true`.
   - **Subsequent turns & tool round-trips**: Pass
     `previous_response_id: self._last_response_id`, `instructions`, `tools`,
     and only the delta `input` (new user prompt or
     `[{"type": "function_call_output", "call_id": ..., "output": ...}]`).
   - **SSE streaming & usage**: Parse Responses API events
     (`response.created`, `response.output_text.delta`, reasoning deltas,
     `response.output_item.added`, `response.function_call_arguments.delta`,
     `response.output_item.done`, `response.completed`, `response.failed` /
     `error`), and map `usage` (`input_tokens`, `output_tokens`,
     `input_tokens_details.cached_tokens`,
     `output_tokens_details.reasoning_tokens`) into `TokenUsage`.
   - **Capability fallback**: Track `_supports_responses_api` on `ProxyBackend`
     (mirroring `_supports_stream_usage`). If turn 1 fails before any output
     with HTTP 404, 405, 501, or a 400/422 rejecting `/responses` / `store` /
     `previous_response_id`, cache `_supports_responses_api = False` and
     transparently retry on `/chat/completions`.
   - **Mid-session recovery**: Maintain a local shadow `self.messages` copy; if
     a chained turn fails with an expired/missing `previous_response_id`,
     switch the session to stateless `/chat/completions` and replay the shadow
     history.

2. **`genai` / `GenAIBackend` (`python3/vimini/common/backends/genai_backend.py`) — Gemini Interactions API**
   - Feature-detect at runtime: require both `use_stateful_api=True` and
     `hasattr(self.client, "interactions")`.
   - Chain turns via `previous_interaction_id` with delta text and
     `function_result` payloads; fall back cleanly to `client.chats.create(...)`
     when the SDK lacks `interactions` or the endpoint/model rejects it.

3. **`anthropic` / `AnthropicBackend` (`python3/vimini/common/backends/anthropic_backend.py`) — Anthropic Message Threads (Beta)**
   - Send header `anthropic-beta: message-threads-2026-08-12` (merged cleanly
     with any user-configured `anthropic-beta` values) on `/v1/messages`
     streaming chat requests when `use_stateful_api=True`.
   - **Turn 1 (`create`)**: Send the full `messages`, `system`, `tools`, and
     fixed fields (`model`, `thinking`, etc.) with
     `"thread": {"type": "create"}`. Capture the response `id` from SSE
     `message_start` and advance `_last_message_id` only after `message_stop`
     completes cleanly (and not on `stop_reason: "refusal"` or fallback model
     responses).
   - **Subsequent turns & tool round-trips (`continue`)**: Send only the new
     delta `messages` (next user turn or `tool_result` blocks) with
     `"thread": {"type": "continue", "previous_message_id": self._last_message_id}`
     and **omit** `system` and `tools` (create-only fields).
   - **Short-lived TTL & replay**: Keep the full local shadow `self.messages`.
     If a `continue` request fails with `404` (`thread_not_found`) or `400`
     (`thread_already_continued`, `thread_continue_in_flight`,
     `thread_fingerprint_mismatch`), replay the full shadow `self.messages`
     plus `system` and `tools` in a fresh `"thread": {"type": "create"}`
     request. If a `continue` immediately following a replay still returns
     `thread_not_found`, degrade that session to stateless `/v1/messages`
     without disabling threading backend-wide.
   - **Capability fallback**: Track `_supports_message_threads` on
     `AnthropicBackend`. If turn 1 fails with an unsupported-thread error
     (`thread_unsupported_request`, HIPAA/Inference hooks, or third-party proxy
     `400`/`422`/`405`/`501`) and a stateless retry without `thread` or the
     beta header succeeds, cache `_supports_message_threads = False` and fall
     back to stateless `/v1/messages`.

### Edge Cases, Privacy & Observability

- **Failed or aborted streams**: Only advance `_last_response_id` /
  `_last_interaction_id` once a response finishes cleanly so subsequent turns
  never chain off an incomplete server response.
- **Privacy / data retention**: Document in `README.md`, `doc/vimini.txt`, and
  `:ViminiGlobalConfig` that stateful endpoints persist turns server-side and
  can be disabled via `"use_stateful_api": false`.
- **Telemetry (`:ViminiStatus`)**: Add `get_session_mode()` on
  `BaseChatSession` (e.g., `"stateful (responses)"`, `"stateful (interactions)"`,
  `"stateful (threads)"`, or `"stateless"`), expose it in
  `ChatSession.get_status_snapshot()`, and
  display it in `python3/vimini/status.py`.

### Implementation Plan

- [x] **Phase 1 — Configuration, Backend Plumbing & Telemetry**
  - Add `use_stateful_api` global config (default `True`) and optional
    per-backend override in `python3/vimini/common/config.py`.
  - Expose `use_stateful_api` in `:ViminiGlobalConfig`
    (`python3/vimini/config.py`).
  - Propagate `use_stateful_api` in `python3/vimini/common/backends/__init__.py`
    and backend constructors; add `get_session_mode()` to `BaseChatSession`
    and surface it in `ChatSession` and `:ViminiStatus`.
- [x] **Phase 2 — OpenAI Responses API (`ProxyBackend`)**
  - Implement Responses API tool schema conversion, SSE parser, usage parser,
    `previous_response_id` delta chaining, local shadow history, turn-1
    capability fallback, and mid-session expired-ID recovery.
- [x] **Phase 3 — Gemini Interactions API (`GenAIBackend`)**
  - Implement runtime `client.interactions` detection,
    `previous_interaction_id` chaining, tool-response deltas, and fallback to
    `client.chats.create(...)`.
- [x] **Phase 4 — Anthropic Message Threads (`AnthropicBackend`)**
  - Implement `/v1/messages` Message Threads beta header merging,
    `thread: create` / `thread: continue` streaming, `message_start`/`message_stop`
    ID tracking, shadow-history replay on `thread_not_found` (with
    `continue_unthreaded` degradation on repeated failure), and turn-1
    capability fallback to stateless `/v1/messages`.
- [x] **Phase 5 — Tests & Documentation**
  - Add unit tests for config defaults/validation/UI, Responses API streaming,
    tool calls, fallback stickiness, mid-session recovery, usage extraction,
    Gemini capability detection/fallback, Anthropic Message Threads streaming,
    replay/fallback, and `:ViminiStatus` display.
  - Update `README.md` and `doc/vimini.txt`.

### Open Questions / Future Extensions

- **OpenAI Conversations API**: Evaluate migrating from `previous_response_id`
  chaining to explicit `conversations` objects if server-side cleanup or shared
  instruction inheritance becomes advantageous.
- **Session teardown cleanup**: Optionally allow best-effort server-side
  deletion of stored responses when a chat session is terminated.
