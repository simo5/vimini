import os
from datetime import datetime
import logging
import re
import json
import subprocess
import time
from vimini.agent.comms import CommSession, build_estimated_usage
from vimini.common.backends.base import measure_payload_chars
from vimini.common.backends import (
    get_client,
    Tool,
    FunctionDeclaration,
    Schema,
    Type,
    ToolResponse,
    BaseClient,
    StreamChunk,
)
from vimini.common.util import (
    list_directory,
    read_file,
    list_git_commits,
    get_git_commit,
    git_grep,
    git_diff,
    get_project_root,
    temporary_git_worktree,
)

logger = logging.getLogger("vimini_agent")

DEFAULT_MAX_TURNS = 30

review_tools = [
    Tool(
        function_declarations=[
            FunctionDeclaration(
                name="read_file",
                description="Reads the content of a file. Only files within the current working directory or its subdirectories can be read. Use sparingly and only as needed.",
                parameters=Schema(
                    type=Type.OBJECT,
                    properties={
                        "filepath": Schema(
                            type=Type.STRING,
                            description="Path to the file to read.",
                        )
                    },
                    required=["filepath"],
                ),
            ),
            FunctionDeclaration(
                name="list_directory",
                description="Reads the list of files and directories in a given path. Cannot list above the current working directory. Use sparingly and only as needed.",
                parameters=Schema(
                    type=Type.OBJECT,
                    properties={
                        "directory_path": Schema(
                            type=Type.STRING,
                            description='The relative path to the directory to list. Defaults to "." for the current directory.',
                        )
                    },
                ),
            ),
            FunctionDeclaration(
                name="list_git_commits",
                description="Lists recent git commits in the repository. Use this to inspect history, identify commit IDs, or track changes to specific files.",
                parameters=Schema(
                    type=Type.OBJECT,
                    properties={
                        "max_count": Schema(
                            type=Type.INTEGER,
                            description="Maximum number of commits to list (default 10, max 50).",
                        ),
                        "revision": Schema(
                            type=Type.STRING,
                            description="Git revision, branch, or range to list commits from (e.g. 'HEAD', 'main', 'HEAD~5..HEAD'). Defaults to 'HEAD'.",
                        ),
                        "file_path": Schema(
                            type=Type.STRING,
                            description="Optional relative file or directory path to filter commits affecting that path.",
                        ),
                    },
                ),
            ),
            FunctionDeclaration(
                name="get_git_commit",
                description="Retrieves the commit message and diff/patch for a specific git commit ID. Use this to inspect what changed in a previous commit.",
                parameters=Schema(
                    type=Type.OBJECT,
                    properties={
                        "commit_id": Schema(
                            type=Type.STRING,
                            description="The commit hash, short hash, or ref to inspect (e.g., 'a1b2c3d', 'HEAD~1').",
                        ),
                        "file_path": Schema(
                            type=Type.STRING,
                            description="Optional relative file path to view diff for that specific file only.",
                        ),
                        "stat_only": Schema(
                            type=Type.BOOLEAN,
                            description="If true, returns only the diffstat instead of the full patch diff. Useful for large commits.",
                        ),
                    },
                    required=["commit_id"],
                ),
            ),
            FunctionDeclaration(
                name="git_grep",
                description="Searches repository code for a keyword or pattern using git grep and returns matching lines with surrounding context lines. Use this to quickly locate code definitions, usages, or snippets without reading whole files.",
                parameters=Schema(
                    type=Type.OBJECT,
                    properties={
                        "pattern": Schema(
                            type=Type.STRING,
                            description="The keyword or search pattern to find.",
                        ),
                        "path": Schema(
                            type=Type.STRING,
                            description="Optional relative file or directory pathspec to limit search (e.g. 'src/' or '*.py').",
                        ),
                        "revision": Schema(
                            type=Type.STRING,
                            description="Optional git revision or commit ref to search (e.g. 'HEAD', 'main'). Defaults to working tree.",
                        ),
                        "context_lines": Schema(
                            type=Type.INTEGER,
                            description="Number of context lines before and after match (default 2, max 10).",
                        ),
                        "ignore_case": Schema(
                            type=Type.BOOLEAN,
                            description="If true, perform case-insensitive search (default false).",
                        ),
                    },
                    required=["pattern"],
                ),
            ),
            FunctionDeclaration(
                name="git_diff",
                description="Shows changes between commits, commit and working tree, staged changes, or working tree changes within the git tree.",
                parameters=Schema(
                    type=Type.OBJECT,
                    properties={
                        "revision": Schema(
                            type=Type.STRING,
                            description="Optional git revision, branch, or range to diff against (e.g. 'HEAD', 'main', 'HEAD~1..HEAD'). If omitted, diffs working tree against index/HEAD.",
                        ),
                        "staged": Schema(
                            type=Type.BOOLEAN,
                            description="If true, show staged changes (git diff --cached).",
                        ),
                        "path": Schema(
                            type=Type.STRING,
                            description="Optional relative file or directory path to limit the diff to that specific path.",
                        ),
                        "stat_only": Schema(
                            type=Type.BOOLEAN,
                            description="If true, returns only the diffstat instead of the full patch diff. Useful for large changes.",
                        ),
                    },
                ),
            ),
        ]
    )
]


def _construct_review_prompt(
    prompt,
    review_content,
    content_source_description,
    security_focus,
    max_turns=DEFAULT_MAX_TURNS,
    current_time=None,
):
    """
    Constructs the prompt for the review.
    """
    if current_time is None:
        current_time_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    elif isinstance(current_time, datetime):
        current_time_str = current_time.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    else:
        current_time_str = str(current_time)

    time_instruction = (
        f"The current date and time is {current_time_str}. "
        "Use this as the reference for the current time when evaluating timestamps, commit dates, or other time-sensitive context."
    )

    if security_focus:
        review_instructions = (
            f"Please review {content_source_description} exclusively for potential security issues or hazards. "
            "Focus on identifying vulnerabilities, insecure coding practices, and potential attack vectors. "
            "Provide clear, actionable suggestions for mitigation. Do not comment on code style, "
            "performance, or other non-security aspects."
        )
    else:
        review_instructions = (
            f"Please review {content_source_description} for potential issues, "
            "improvements, best practices, and any possible bugs. "
            "Provide a concise summary and actionable suggestions."
        )

    tools_guideline = (
        "You have access to `read_file`, `list_directory`, `git_grep`, `git_diff`, `list_git_commits`, and `get_git_commit` tools to inspect project files, "
        "directory structure, search code snippets, and inspect git commit history if you need additional context to perform an accurate review. "
        "Directory listing, file reading, code searching, and commit inspections should be used sparingly and only as needed. "
        f"There is a maximum limit of {max_turns} tool iterations, so inspect only essential files and conclude your review promptly."
    )

    prompt_text = (
        f"{time_instruction}\n\n"
        f"{review_instructions}\n\n"
        f"{tools_guideline}\n\n"
        "--- CONTENT TO REVIEW ---\n"
        f"{review_content}\n"
        "--- END CONTENT TO REVIEW ---"
        f"\n{prompt}\n"
    )
    return prompt_text


def _execute_review_stream(
    session,
    req_id,
    conn,
    chat_session,
    initial_prompt,
    project_root,
    verbose=False,
    save=False,
    commit_sha=None,
    max_turns=DEFAULT_MAX_TURNS,
):
    """
    Executes a review stream loop, handling tool calls (read_file, list_directory)
    automatically until completion or reaching max_turns limit.
    Output batching is done only when save is True, otherwise thoughts and text chunks
    are streamed directly to the client.
    """
    accumulator = []
    current_input = initial_prompt
    turn = 0
    while True:
        if not session._check_running(req_id, conn):
            break

        session.set_state("streaming")
        call_start = time.monotonic()
        first_token_ttft = None
        call_usage = None
        output_chars = 0
        thought_chars = 0
        input_chars = measure_payload_chars(current_input)

        response_stream = chat_session.send_message_stream(current_input)
        pending_tool_calls = []

        for chunk in response_stream:
            if not session._check_running(req_id, conn):
                break

            if isinstance(chunk, StreamChunk):
                if chunk.usage is not None and chunk.usage.has_data():
                    call_usage = chunk.usage
                if chunk.thought and not save:
                    if first_token_ttft is None:
                        first_token_ttft = time.monotonic() - call_start
                    thought_chars += len(chunk.thought)
                    session.set_state("thinking")
                    session.send_response(
                        req_id,
                        conn,
                        result={
                            "status": "thought",
                            "thought": chunk.thought,
                            "verbose": verbose,
                        },
                    )
                elif chunk.thought:
                    if first_token_ttft is None:
                        first_token_ttft = time.monotonic() - call_start
                    thought_chars += len(chunk.thought)
                    session.set_state("thinking")
                if chunk.text:
                    if first_token_ttft is None:
                        first_token_ttft = time.monotonic() - call_start
                    output_chars += len(chunk.text)
                    session.set_state("streaming")
                    if save:
                        accumulator.append(chunk.text)
                    else:
                        session.send_response(
                            req_id,
                            conn,
                            result={"status": "chunk", "text": chunk.text},
                        )
                if chunk.tool_calls:
                    for tc in chunk.tool_calls:
                        pending_tool_calls.append(tc)
            elif (
                hasattr(chunk, "candidates")
                and chunk.candidates
                and chunk.candidates[0].content
                and chunk.candidates[0].content.parts
            ):
                candidate = chunk.candidates[0]
                modified_text = ""
                for part in candidate.content.parts:
                    if hasattr(part, "function_call") and part.function_call:
                        pending_tool_calls.append(part.function_call)
                    elif getattr(part, "thought", False):
                        thought_chunk = getattr(part, "text", "") or ""
                        if thought_chunk:
                            if first_token_ttft is None:
                                first_token_ttft = time.monotonic() - call_start
                            thought_chars += len(thought_chunk)
                            session.set_state("thinking")
                            if not save:
                                session.send_response(
                                    req_id,
                                    conn,
                                    result={
                                        "status": "thought",
                                        "thought": thought_chunk,
                                        "verbose": verbose,
                                    },
                                )
                    elif hasattr(part, "text") and part.text:
                        modified_text += part.text

                if modified_text:
                    if first_token_ttft is None:
                        first_token_ttft = time.monotonic() - call_start
                    output_chars += len(modified_text)
                    session.set_state("streaming")
                    if save:
                        accumulator.append(modified_text)
                    else:
                        session.send_response(
                            req_id,
                            conn,
                            result={"status": "chunk", "text": modified_text},
                        )
            elif hasattr(chunk, "text"):
                try:
                    if chunk.text:
                        if first_token_ttft is None:
                            first_token_ttft = time.monotonic() - call_start
                        output_chars += len(chunk.text)
                        session.set_state("streaming")
                        if save:
                            accumulator.append(chunk.text)
                        else:
                            session.send_response(
                                req_id,
                                conn,
                                result={"status": "chunk", "text": chunk.text},
                            )
                except Exception:
                    pass

        duration = time.monotonic() - call_start
        if call_usage is None:
            call_usage = build_estimated_usage(input_chars, output_chars, thought_chars)
        session.record_usage(call_usage, duration=duration, ttft=first_token_ttft)

        if not pending_tool_calls or not session._check_running(req_id, conn):
            break

        turn += 1
        with session._telemetry_lock:
            session.current_turn = turn
        if max_turns is not None and turn > max_turns:
            session.limit_reached = True
            logger.warning(
                f"Review reached maximum tool iteration limit ({max_turns})."
            )
            stop_msg = f"\n\n[Review stopped: Maximum tool iteration limit ({max_turns}) reached.]\n"
            if save:
                accumulator.append(stop_msg)
            else:
                session.send_response(
                    req_id,
                    conn,
                    result={"status": "chunk", "text": stop_msg},
                )
            break

        responses = []
        for tool_call in pending_tool_calls:
            args_dict = dict(tool_call.args) if tool_call.args else {}
            logger.info(f"Review tool call: {tool_call.name}({args_dict})")
            args_str = json.dumps(args_dict) if args_dict else ""
            call_id = getattr(tool_call, "call_id", None)

            if save:
                commit_prefix = f"Commit {commit_sha[:7]} " if commit_sha else ""
                session.send_response(
                    req_id,
                    conn,
                    result={
                        "status": "progress",
                        "message": f"{commit_prefix}tool call: {tool_call.name}({args_str})",
                    },
                )
            else:
                session.send_response(
                    req_id,
                    conn,
                    result={
                        "status": "tool_use_requested",
                        "tool": tool_call.name,
                        "args": args_dict,
                        "text": f"\n[Agent requested tool execution: {tool_call.name}({args_str})]\n",
                    },
                )

            session.set_state("running_tool", tool_call.name)
            try:
                if tool_call.name == "list_directory":
                    dir_path = args_dict.get("directory_path", ".")
                    raw_result = list_directory(dir_path, project_root=project_root)
                elif tool_call.name == "read_file":
                    filepath = args_dict.get("filepath", "")
                    raw_result = read_file(filepath, project_root=project_root)
                elif tool_call.name == "list_git_commits":
                    max_count = args_dict.get("max_count", 10)
                    revision = args_dict.get("revision", "HEAD")
                    file_path = args_dict.get("file_path")
                    raw_result = list_git_commits(
                        project_root=project_root,
                        max_count=max_count,
                        revision=revision,
                        file_path=file_path,
                    )
                elif tool_call.name == "get_git_commit":
                    commit_id = args_dict.get("commit_id", "")
                    file_path = args_dict.get("file_path")
                    stat_only = bool(args_dict.get("stat_only", False))
                    raw_result = get_git_commit(
                        commit_id=commit_id,
                        project_root=project_root,
                        file_path=file_path,
                        stat_only=stat_only,
                    )
                elif tool_call.name == "git_grep":
                    pattern = args_dict.get("pattern", "")
                    path_arg = args_dict.get("path")
                    revision = args_dict.get("revision")
                    context_lines = args_dict.get("context_lines", 2)
                    ignore_case = bool(args_dict.get("ignore_case", False))
                    raw_result = git_grep(
                        pattern=pattern,
                        project_root=project_root,
                        path=path_arg,
                        revision=revision,
                        context_lines=context_lines,
                        ignore_case=ignore_case,
                    )
                elif tool_call.name == "git_diff":
                    revision = args_dict.get("revision")
                    staged = bool(args_dict.get("staged", False))
                    path_arg = args_dict.get("path")
                    stat_only = bool(args_dict.get("stat_only", False))
                    raw_result = git_diff(
                        project_root=project_root,
                        revision=revision,
                        staged=staged,
                        path=path_arg,
                        stat_only=stat_only,
                    )
                else:
                    raw_result = f"Unknown tool: {tool_call.name}"
            except Exception as e:
                raw_result = f"Error executing {tool_call.name}: {e}"

            is_error = raw_result.startswith(
                ("Error", "Security error", "Unknown tool")
            )
            session.record_tool_call(
                tool_call.name, outcome="failed" if is_error else "ok"
            )
            if is_error:
                logger.warning(
                    f"Review tool call failed: {tool_call.name}({args_dict}) -> {raw_result}"
                )
                if save:
                    err_line = (
                        raw_result.strip().splitlines()[0]
                        if raw_result
                        else "Tool execution failed"
                    )
                    commit_prefix = f"Commit {commit_sha[:7]} " if commit_sha else ""
                    session.send_response(
                        req_id,
                        conn,
                        result={
                            "status": "progress",
                            "message": f"{commit_prefix}tool call failed: {err_line}",
                            "error": True,
                        },
                    )

            if max_turns is not None:
                remaining = max_turns - turn
                if turn == max_turns:
                    note = f"\n\n[Note: Maximum tool iteration limit reached ({max_turns}). Please conclude your review now without requesting further tool calls.]"
                elif remaining <= 3:
                    note = (
                        f"\n\n[Note: Tool iteration {turn}/{max_turns} ({remaining} remaining). "
                        "Wrap up code inspections and prepare to conclude your review.]"
                    )
                elif turn >= max_turns // 2:
                    note = f"\n\n[Note: Tool iteration {turn}/{max_turns} ({remaining} remaining).]"
                else:
                    note = ""
                result_text = raw_result + note
            else:
                result_text = raw_result

            responses.append(
                ToolResponse(
                    name=tool_call.name,
                    response={"result": result_text},
                    call_id=call_id,
                )
            )

        current_input = responses

    return "".join(accumulator)


class ReviewSession(CommSession):
    def __init__(self, req_id, result_queue, agent_config=None, request=None):
        super().__init__(
            req_id, result_queue, agent_config=agent_config, request=request
        )
        self.method = "review"
        self.limit_reached = False
        self.review_mode = "interactive"
        self.total_commits = 0
        self.current_commit_index = 0
        self.current_commit_sha = ""
        self.current_turn = 0
        self.max_turns = DEFAULT_MAX_TURNS

    def get_status_snapshot(self):
        snap = super().get_status_snapshot()
        with self._telemetry_lock:
            snap["review_mode"] = self.review_mode
            snap["total_commits"] = self.total_commits
            snap["current_commit_index"] = self.current_commit_index
            snap["current_commit_sha"] = self.current_commit_sha
            snap["current_turn"] = self.current_turn
            snap["max_turns"] = self.max_turns
        return snap

    def _check_running(self, current_req_id, conn):
        unhandled_items = []
        while not self.cmd_queue.empty():
            try:
                cmd_item = self.cmd_queue.get_nowait()
                if isinstance(cmd_item, tuple) and len(cmd_item) == 3:
                    c_req_id, c_params, c_conn = cmd_item
                else:
                    c_params, c_conn = cmd_item
                    c_req_id = current_req_id
                if isinstance(c_params, dict) and c_params.get("terminate"):
                    logger.info(f"Terminating ReviewSession for req_id: {self.req_id}")
                    self._final_status = "terminated"
                    self.set_state("terminated")
                    self.running = False
                    self.send_response(
                        c_req_id, c_conn, result={"status": "terminated"}
                    )
                    break
                else:
                    unhandled_items.append(cmd_item)
            except Exception:
                break

        for item in unhandled_items:
            self.cmd_queue.put(item)

        return self.running

    def _process_command(self, req_id, params, conn):
        params = params if isinstance(params, dict) else {}
        if params.get("terminate"):
            logger.info(f"Terminating ReviewSession for req_id: {self.req_id}")
            self._final_status = "terminated"
            self.set_state("terminated")
            self.running = False
            self.send_response(req_id, conn, result={"status": "terminated"})
            return

        if params.get("batch") or params.get("save"):
            self._handle_batch_review(req_id, params, conn)
            return

        self._handle_interactive_review(req_id, params, conn)

    def _handle_batch_review(self, req_id, params, conn):
        agent_config = self.agent_config or {}
        model = agent_config.get("model")

        prompt = params.get("prompt", "")
        security_focus = params.get("security_focus", False)
        verbose = params.get("verbose", False)
        max_turns = params.get("max_turns")
        if max_turns is None:
            max_turns = agent_config.get(
                "max_turns",
                agent_config.get(
                    "review_max_turns", agent_config.get("max_review_turns")
                ),
            )
        if max_turns is None:
            max_turns = DEFAULT_MAX_TURNS
        try:
            max_turns = int(max_turns)
            if max_turns <= 0:
                max_turns = DEFAULT_MAX_TURNS
        except (ValueError, TypeError):
            max_turns = DEFAULT_MAX_TURNS

        repo_path = params.get("project_root")
        if not repo_path:
            repo_path = get_project_root()
        commit_list = params.get("commit_list", [])
        target_dir = params.get("target_dir", repo_path)
        worktree_ref = params.get("worktree_ref")

        with self._telemetry_lock:
            self.review_mode = "batch"
            self.project_root = repo_path
            self.total_commits = len(commit_list)
            self.max_turns = max_turns
            self.backend_name = str(agent_config.get("backend") or self.backend_name)
            self.model_name = str(model or self.model_name)

        try:
            client = get_client(config=agent_config)
            total_commits = len(commit_list)
            any_limit_reached = False

            with temporary_git_worktree(repo_path, worktree_ref) as active_root:
                for index, commit_sha in enumerate(commit_list):
                    if not self._check_running(req_id, conn):
                        break
                    patch_num = index + 1
                    with self._telemetry_lock:
                        self.current_commit_index = patch_num
                        self.current_commit_sha = commit_sha[:7]
                        self.current_turn = 0
                    status_msg = f"Reviewing commit {patch_num}/{total_commits}: {commit_sha[:7]}... (Async)"
                    self.send_response(
                        req_id,
                        conn,
                        result={"status": "progress", "message": status_msg},
                    )

                    if active_root != repo_path:
                        subprocess.run(
                            [
                                "git",
                                "-C",
                                active_root,
                                "checkout",
                                "--detach",
                                commit_sha,
                            ],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            check=False,
                        )

                    cmd_show = ["git", "-C", repo_path, "show", commit_sha]
                    result_show = subprocess.run(
                        cmd_show,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                    )
                    if result_show.returncode != 0:
                        err = (result_show.stderr or "git show failed.").strip()
                        self.send_response(
                            req_id,
                            conn,
                            result={
                                "status": "progress",
                                "message": f"Skipping {commit_sha[:7]}: {err}",
                                "error": True,
                            },
                        )
                        continue
                    review_content_single = result_show.stdout

                    prompt_text = _construct_review_prompt(
                        prompt,
                        review_content_single,
                        f"the output of `git show {commit_sha[:7]}`",
                        security_focus,
                        max_turns=max_turns,
                    )

                    try:
                        if isinstance(client, BaseClient) or not hasattr(
                            client, "chats"
                        ):
                            chat = client.create_chat(
                                model=model,
                                tools=review_tools,
                                verbose=verbose,
                            )
                        else:
                            chat = client.chats.create(model=model, config=None)

                        self.limit_reached = False
                        content = _execute_review_stream(
                            self,
                            req_id,
                            conn,
                            chat,
                            prompt_text,
                            active_root,
                            verbose=verbose,
                            save=True,
                            commit_sha=commit_sha,
                            max_turns=max_turns,
                        )

                        if not self.running:
                            break

                        if self.limit_reached:
                            any_limit_reached = True
                            self.send_response(
                                req_id,
                                conn,
                                result={
                                    "status": "progress",
                                    "message": f"Commit {commit_sha[:7]}: Reached maximum tool iteration limit ({max_turns})",
                                    "error": True,
                                },
                            )

                        subject_cmd = [
                            "git",
                            "-C",
                            repo_path,
                            "log",
                            "-1",
                            "--pretty=%s",
                            commit_sha,
                        ]
                        subject_result = subprocess.run(
                            subject_cmd,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            check=False,
                        )
                        subject = (
                            subject_result.stdout.strip()
                            if subject_result.returncode == 0
                            else "commit"
                        )

                        sanitized_subject = (
                            re.sub(r"[^a-zA-Z0-9]+", "-", subject).strip("-").lower()
                        )
                        sanitized_subject = sanitized_subject[:50]

                        filename = f"{patch_num:04d}-{sanitized_subject}.review.txt"
                        filepath = os.path.join(target_dir, filename)

                        with open(filepath, "w", encoding="utf-8") as f:
                            f.write(content)

                        self.send_response(
                            req_id,
                            conn,
                            result={
                                "status": "progress",
                                "message": f"Saved review to {filename}",
                            },
                        )

                    except Exception as e:
                        logger.error(
                            f"Error reviewing commit {commit_sha[:7]}: {e}",
                            exc_info=True,
                        )
                        self.send_response(
                            req_id,
                            conn,
                            result={
                                "status": "progress",
                                "message": f"Error reviewing {commit_sha[:7]}: {e}",
                                "error": True,
                            },
                        )

            if not self.running:
                return

            self._final_status = "completed"
            self.set_state("completed")
            result = {
                "status": "batch_completed",
                "message": "All reviews completed and saved.",
            }
            if any_limit_reached:
                result["message"] = (
                    f"All reviews completed with warnings (reached maximum limit of {max_turns} turns)."
                )
                result["limit_reached"] = True

            self.send_response(req_id, conn, result=result)
        except Exception as e:
            logger.error(
                f"Error in batch ReviewSession for req_id {req_id}: {e}", exc_info=True
            )
            self._final_status = "error"
            self.record_error()
            self.set_state("error", str(e)[:80])
            self.send_response(
                req_id, conn, result={"status": "error", "error": str(e)}
            )
        finally:
            self.running = False

    def _handle_interactive_review(self, req_id, params, conn):
        agent_config = self.agent_config or {}
        model = agent_config.get("model")

        prompt = params.get("prompt", "")
        review_content = params.get("review_content", "")
        content_source_description = params.get("content_source_description", "")
        security_focus = params.get("security_focus", False)
        verbose = params.get("verbose", False)
        max_turns = params.get("max_turns")
        if max_turns is None:
            max_turns = agent_config.get(
                "max_turns",
                agent_config.get(
                    "review_max_turns", agent_config.get("max_review_turns")
                ),
            )
        if max_turns is None:
            max_turns = DEFAULT_MAX_TURNS
        try:
            max_turns = int(max_turns)
            if max_turns <= 0:
                max_turns = DEFAULT_MAX_TURNS
        except (ValueError, TypeError):
            max_turns = DEFAULT_MAX_TURNS

        project_root = params.get("project_root")
        if not project_root:
            project_root = get_project_root()
        worktree_ref = params.get("worktree_ref")

        with self._telemetry_lock:
            self.review_mode = "interactive"
            self.project_root = project_root
            self.max_turns = max_turns
            self.backend_name = str(agent_config.get("backend") or self.backend_name)
            self.model_name = str(model or self.model_name)

        try:
            client = get_client(config=agent_config)

            prompt_text = _construct_review_prompt(
                prompt,
                review_content,
                content_source_description,
                security_focus,
                max_turns=max_turns,
            )

            if isinstance(client, BaseClient) or not hasattr(client, "chats"):
                chat = client.create_chat(
                    model=model,
                    tools=review_tools,
                    verbose=verbose,
                )
            else:
                chat = client.chats.create(model=model, config=None)

            self.limit_reached = False
            with temporary_git_worktree(project_root, worktree_ref) as active_root:
                _execute_review_stream(
                    self,
                    req_id,
                    conn,
                    chat,
                    prompt_text,
                    active_root,
                    verbose=verbose,
                    save=False,
                    max_turns=max_turns,
                )

            if not self.running:
                return

            self._final_status = "completed"
            self.set_state("completed")
            result = {
                "status": "completed",
            }

            if self.limit_reached:
                result["limit_reached"] = True
                result["max_turns"] = max_turns

            self.send_response(req_id, conn, result=result)
        except Exception as e:
            logger.error(
                f"Error in ReviewSession for req_id {req_id}: {e}", exc_info=True
            )
            self._final_status = "error"
            self.record_error()
            self.set_state("error", str(e)[:80])
            self.send_response(
                req_id, conn, result={"status": "error", "error": str(e)}
            )
        finally:
            self.running = False
