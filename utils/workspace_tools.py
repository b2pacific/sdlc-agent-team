"""Workspace-scoped tools for LLM agents.

When an agent (PM, Planner, Debugger) operates on a task whose workspace
is on the local filesystem (either the default per-task subdir under
WORKSPACE_DIR or a user-supplied external repo via `workspace_path`), it
needs a way to read files and run read-only commands inside that
workspace mid-LLM-call. The global `tool_runner` only exposes HTTP-shaped
tools (fetch_url, fetch_github_issue, etc.), which forces the model to
hallucinate or to misuse fetch_url with file:// URLs.

`WorkspaceToolRunner` wraps any base runner and adds scoped tools to read,
write and edit files and to run commands, all relative to the wrapped
workspace. Each agent only gets the ones its capabilities allow.
"""
from __future__ import annotations
import logging
import os
import re
import subprocess

from config import QA_COMMAND_TIMEOUT
from utils import original_code, sandbox
from utils.command_policy import check_command
from utils.safe_env import scrubbed_env
from utils.stage_context import get_stage, is_cancelled
from utils.tool_runner import tool_runner, _is_module_cache_path

logger = logging.getLogger(__name__)

# The descriptions below name Unix tools, which cmd.exe doesn't have.
_SHELL_NOTE = (
    " This is Windows cmd.exe: use dir, type, findstr, copy, move, del, mkdir instead of "
    "ls, cat, grep, cp, mv, rm, mkdir -p; quote with double quotes only; run venv programs "
    "as .venv\\Scripts\\python. No bash."
) if os.name == "nt" else ""

# Agents built a throwaway venv per stage and ended the test run with `rm -rf` of
# it, which needs approval, so the whole command was refused and run again.
_TEMP_NOTE = (
    " Leave temporary files and folders where they are: they are cleaned up for you, and "
    "a command that also deletes them may be refused as a whole."
)
_INSTALL_NOTE = (
    " Packages you install are private to this task and stay available to later steps, so "
    "unless the project has its own environment, install Python packages with "
    "`python3 -m pip install <package>` and don't create a virtual environment."
)

WORKSPACE_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "read_workspace_file",
            "description": (
                "Read a file from the task's local workspace. Use this to "
                "inspect actual source files (structs, functions, imports, "
                "tests) before writing the spec or plan that touches them. "
                "Paths are relative to the workspace root. Long files come in "
                "parts: when `truncated` is true, call again with start_line "
                "set to `next_line`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "File path relative to workspace root.",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "First line to return, from 1. Default 1.",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_workspace_command",
            "description": (
                "Run a read-only shell command (grep, find, cat, head, ls, "
                "wc, git log, etc.) in the workspace to explore repository "
                "structure before writing plan steps."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Shell command to run with cwd=workspace." + _SHELL_NOTE,
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_workspace_file",
            "description": (
                "Write or overwrite a file in the task's local workspace. "
                "Creates parent directories as needed. Use this to create new "
                "files; to change part of an existing file use "
                "edit_workspace_file. Paths are relative to the workspace root."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "File path relative to workspace root.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Full content to write to the file.",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_workspace_file",
            "description": (
                "Replace text in an existing workspace file, leaving the rest "
                "untouched. old_text must match the file exactly, including "
                "indentation, and occur once unless replace_all is true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "File path relative to workspace root.",
                    },
                    "old_text": {"type": "string", "description": "Exact text to replace."},
                    "new_text": {"type": "string", "description": "Text to put in its place."},
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace every occurrence. Default false.",
                    },
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "Run a shell command with side effects in the workspace — "
                "package installs (pip install, npm install, go get), builds "
                "(go build, cargo build, make), test runners (pytest, go test, "
                "npm test), or any other command that mutates state. "
                "stdout/stderr and returncode are returned."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Shell command to run with cwd=workspace." + _SHELL_NOTE,
                    },
                },
                "required": ["command"],
            },
        },
    },
]

# Definitions exposed only to agents that can mutate the workspace (CodingAgent).
CODING_TOOL_DEFINITIONS = WORKSPACE_TOOL_DEFINITIONS

_ALL_WORKSPACE_TOOLS = frozenset(d["function"]["name"] for d in WORKSPACE_TOOL_DEFINITIONS)


def workspace_tools_for(agent) -> frozenset:
    """Workspace tools *agent* may use, from its capabilities.

    read needs `workspace` in can_read, write needs `workspace` in can_write,
    the shell tools need `shell_exec`. Outside a pipeline stage (no agent:
    unit tests, eval scripts) every tool is available, as before.
    """
    from utils.capabilities import CAPABILITY_MATRIX
    from utils.tool_groups import TOOL_GROUPS
    if not agent:
        return _ALL_WORKSPACE_TOOLS
    caps = CAPABILITY_MATRIX.get(agent)
    if caps is None:
        return frozenset()
    names: set = set()
    if "workspace" in caps.can_read:
        names.update(TOOL_GROUPS["workspace_read"])
    if "workspace" in caps.can_write:
        names.update(TOOL_GROUPS["workspace_write"])
    if "shell_exec" in caps.can_read | caps.can_write:
        names.update(TOOL_GROUPS["workspace_exec"])
    return frozenset(names)

_WORKSPACE_FILE_MAX = 12_000   # chars per read_workspace_file call
_WORKSPACE_CMD_MAX = 6_000     # chars of stdout returned per command
_WORKSPACE_ERR_MAX = 2_000     # chars of stderr returned per command


def clip_output(text: str, limit: int) -> str:
    """Shorten command output to about *limit* chars, keeping both ends.

    Test runners and compilers print the failure and the totals last, so the
    end gets two thirds of the room.
    """
    text = text or ""
    if len(text) <= limit:
        return text
    head = limit // 3
    tail = limit - head
    return (f"{text[:head]}\n... [{len(text) - limit} characters omitted] ...\n"
            f"{text[-tail:]}")

# git add -A or --all NOT followed by a path (end of statement or shell operator)
_GIT_ADD_ALL_RE = re.compile(
    r'\bgit add\s+(-A|--all)'
    r'(?=\s*(?:&&|\|\||;|$|\n))'
)
# git commit -am "msg" → git commit -m "msg"
_GIT_COMMIT_AM_RE = re.compile(r'\bgit commit(\s+(?:[^-\s]\S*\s+)*)-am\b')
# standalone -a flag in git commit
_GIT_COMMIT_A_RE = re.compile(r'\bgit commit(\s+[^;|&\n]*?)\s+-a\b')
# --all flag in git commit
_GIT_COMMIT_ALL_RE = re.compile(r'\bgit commit(\s+[^;|&\n]*?)\s+--all\b')


def _scope_git_staging(command: str) -> str:
    """Prevent git staging from escaping the workspace directory.

    `git add -A` without a path argument stages the entire repo working tree
    (Git 2.x), not just cwd.  Appending `.` scopes it to the workspace.
    `git commit -a`/`--all` auto-stages all tracked changes before committing;
    removing the flag delegates staging to the preceding `git add .` call.
    """
    command = _GIT_ADD_ALL_RE.sub(r'git add \1 .', command)
    command = _GIT_COMMIT_AM_RE.sub(r'git commit\1-m', command)
    command = _GIT_COMMIT_A_RE.sub(r'git commit\1', command)
    command = _GIT_COMMIT_ALL_RE.sub(r'git commit\1', command)
    return command


class WorkspaceToolRunner:
    """Wraps a base tool runner and adds workspace-scoped file/command tools.

    Tool dispatches are journalled into ``self._call_log`` so the coding
    agent's outcome resolver can use the tool-call history as evidence of
    real work — even when the workspace itself is empty (e.g. the model
    wrote to an absolute path outside the workspace via ``run_command``).
    Each entry is small (no full args, no full output) and capped to
    bound memory on long runs.
    """

    _CALL_LOG_CAP = 500   # bounds memory; coding loops rarely exceed 120 tool calls

    def __init__(self, workspace: str, base_runner=None, original_commit: str | None = None):
        self._workspace = workspace
        self._base = base_runner if base_runner is not None else tool_runner
        self._call_log: list[dict] = []
        stage = get_stage()
        self._agent = stage.agent if stage else ""
        self._allowed = workspace_tools_for(self._agent)
        # With the task's starting commit, agents can also run things on the old code.
        self._original = (original_commit if "run_command" in self._allowed
                          and original_code.available(workspace, original_commit) else None)
        self.original_output: list[str] = []        # full output of the runs on it

    @property
    def definitions(self) -> list:
        return self._base.definitions + [
            self._with_notes(d) for d in WORKSPACE_TOOL_DEFINITIONS
            if d["function"]["name"] in self._allowed
        ] + ([original_code.TOOL_DEFINITION] if self._original else [])

    @staticmethod
    def _with_notes(definition: dict) -> dict:
        fn = definition["function"]
        if fn["name"] != "run_command":
            return definition
        # Only the sandbox redirects installs; without it pip changes the user's Python.
        notes = _TEMP_NOTE + (_INSTALL_NOTE if sandbox.status().active else "")
        return {**definition, "function": {**fn, "description": fn["description"] + notes}}

    @property
    def call_log(self) -> list[dict]:
        """Read-only snapshot of dispatch journal. Used by the coding resolver."""
        return list(self._call_log)

    def _record(self, name: str, args: dict, result: dict) -> None:
        if len(self._call_log) >= self._CALL_LOG_CAP:
            return
        # Capture a short, safe snippet — never the full content/output.
        snippet = ""
        if "command" in args:
            snippet = str(args["command"])[:200]
        elif "path" in args:
            snippet = str(args["path"])[:200]
        entry = {
            "name": name,
            "args_snippet": snippet,
            "returncode": result.get("returncode"),
            "error_flag": bool(result.get("error")),
        }
        self._call_log.append(entry)

    def execute(self, name: str, args: dict) -> dict:
        if (name in _ALL_WORKSPACE_TOOLS or name == original_code.TOOL_NAME) and is_cancelled():
            # The stage that owns this call blew its wall-clock budget and a
            # retry may already be working in this workspace. Refuse.
            result = {
                "error": "This stage was cancelled (wall-clock budget exceeded). "
                         "Stop and return your final answer now.",
                "cancelled": True,
            }
            self._record(name, args, result)
            return result
        if name in _ALL_WORKSPACE_TOOLS and name not in self._allowed:
            return {"error": f"Tool '{name}' is not available to agent '{self._agent}'."}
        if name == "read_workspace_file":
            result = self._read_file(args.get("path", ""), args.get("start_line") or 1)
        elif name == "run_workspace_command":
            result = self._run_command(args.get("command", ""), read_only=True)
        elif name == "write_workspace_file":
            result = self._write_file(args.get("path", ""), args.get("content", ""))
        elif name == "edit_workspace_file":
            result = self._edit_file(args.get("path", ""), args.get("old_text", ""),
                                     args.get("new_text", ""),
                                     bool(args.get("replace_all")))
        elif name == "run_command":
            result = self._run_command(args.get("command", ""))
        elif name == original_code.TOOL_NAME:
            result = (self._run_command(args.get("command", ""), original=True) if self._original
                      else {"error": "This task did not start from existing code."})
        else:
            return self._base.execute(name, args)
        self._record(name, args, result)
        return result

    def _strip_workspace_prefix(self, path: str) -> str:
        """Undo a model re-stating the workspace's own location in a relative path.

        Models shown ``LOCAL WORKSPACE: /…/sdlc-agent-team/workspace/<task>``
        sometimes pass ``workspace/<task>/foo.py``, which used to land in a
        nested ``workspace/<task>/workspace/<task>/foo.py`` copy (an eval run's
        QA wrote its tests there, then ran the coding agent's tests instead).
        When the leading components of a relative path equal the trailing
        components of the workspace path, and the workspace has no real
        directory by that first name, drop them.
        """
        if not path or os.path.isabs(path):
            return path
        parts = [p for p in os.path.normpath(path).split(os.sep) if p not in ("", ".")]
        if len(parts) < 2 or os.path.exists(os.path.join(self._workspace, parts[0])):
            return path
        ws_parts = os.path.realpath(self._workspace).split(os.sep)
        for k in range(min(len(parts) - 1, len(ws_parts)), 0, -1):
            if parts[:k] == ws_parts[-k:]:
                stripped = os.path.join(*parts[k:])
                logger.info(
                    "workspace path %r re-stated the workspace location; using %r",
                    path, stripped,
                )
                return stripped
        return path

    def _resolve(self, path: str) -> str | None:
        """Resolve a path inside the workspace, refusing escapes."""
        if not path:
            return None
        path = self._strip_workspace_prefix(path)
        full = os.path.realpath(os.path.join(self._workspace, path))
        ws = os.path.realpath(self._workspace)
        if full != ws and not full.startswith(ws + os.sep):
            return None
        return full

    def _resolve_for_write(self, path: str) -> tuple[str | None, str]:
        """(absolute path, "") or (None, why this path may not be written)."""
        full = self._resolve(path)
        if full is None:
            return None, f"Path escapes workspace boundary: {path!r}"
        rel_parts = os.path.relpath(full, os.path.realpath(self._workspace)).split(os.sep)
        if ".git" in rel_parts:
            return None, f"Writing inside .git is not allowed: {path!r}"
        return full, ""

    def _edit_file(self, path: str, old: str, new: str, replace_all: bool) -> dict:
        full, problem = self._resolve_for_write(path)
        if full is None:
            return {"error": problem}
        if not old:
            return {"error": "old_text is empty. Use write_workspace_file to create a file."}
        try:
            # newline="" and strict decoding: an edit must not alter line
            # endings or undecodable bytes elsewhere in the file.
            with open(full, encoding="utf-8", newline="") as f:
                content = f.read()
            if old not in content and "\r\n" in content:
                old = old.replace("\r\n", "\n").replace("\n", "\r\n")
                new = new.replace("\r\n", "\n").replace("\n", "\r\n")
            count = content.count(old)
            if count == 0:
                return {"error": f"old_text not found in {path}. Read the file and copy "
                                 f"the text exactly, including indentation."}
            if count > 1 and not replace_all:
                return {"error": f"old_text occurs {count} times in {path}. Include more "
                                 f"surrounding text, or set replace_all."}
            with open(full, "w", encoding="utf-8", newline="") as f:
                f.write(content.replace(old, new))
            return {"replaced": count, "path": path}
        except FileNotFoundError:
            return {"error": f"File not found: {path}"}
        except UnicodeDecodeError:
            return {"error": f"{path} is not UTF-8 text; it can't be edited with this tool."}
        except Exception as e:
            return {"error": str(e)}

    def _write_file(self, path: str, content: str) -> dict:
        full, problem = self._resolve_for_write(path)
        if full is None:
            return {"error": problem}
        try:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
            return {"written": len(content), "path": path}
        except Exception as e:
            return {"error": str(e)}

    def _read_file(self, path: str, start_line: int = 1) -> dict:
        full = self._resolve(path)
        if full is None:
            return {"error": f"Path escapes workspace boundary: {path!r}"}
        if os.path.isdir(full):
            return {
                "error": (
                    f"{path!r} is a directory, not a file. Use "
                    f"run_workspace_command with `ls` or `find` to list "
                    f"directory contents first."
                ),
            }
        try:
            start = max(1, int(start_line))
            parts: list[str] = []
            size = 0
            next_line = None
            with open(full, errors="replace") as f:
                for number, line in enumerate(f, 1):
                    if number < start:
                        continue
                    if size + len(line) > _WORKSPACE_FILE_MAX:
                        if not parts:       # a single line longer than the limit
                            parts.append(line[:_WORKSPACE_FILE_MAX])
                            number += 1
                        next_line = number
                        break
                    parts.append(line)
                    size += len(line)
            result = {"content": "".join(parts), "truncated": next_line is not None}
            if next_line is not None:
                result["next_line"] = next_line
            return result
        except FileNotFoundError:
            return {"error": f"File not found: {path}"}
        except Exception as e:
            return {"error": str(e)}

    def _run_command(self, command: str, read_only: bool = False,
                     original: bool = False) -> dict:
        # Block direct access to module-cache paths (Go mod cache, site-packages,
        # ~/.m2, ~/.gradle). Agents must use resolve_dependency / read_dependency_source
        # tools instead so all dependency access is version-checked and cited.
        expanded = os.path.expanduser(command)
        if _is_module_cache_path(expanded):
            return {
                "error": (
                    "Direct access to module-cache paths is blocked. "
                    "Use resolve_dependency / read_dependency_source tools instead."
                )
            }
        command = _scope_git_staging(command)
        stage = get_stage()
        decision = check_command(
            command, self._workspace, read_only=read_only,
            task_id=stage.task_id if stage else "",
            agent=stage.agent if stage else "",
            db=stage.db if stage else None,
        )
        if not decision.allowed:
            logger.warning(
                "[%s] blocked command (%s): %s",
                stage.task_id if stage else "-", decision.reason, command[:200],
            )
            return decision.as_error()
        # LLM-chosen commands get a credential-free environment: no API keys,
        # no GitHub token, no git credential helper, no SSH agent.
        # LLM-chosen commands run in the OS sandbox (utils/sandbox.py).
        try:
            if original:
                result = original_code.run(command, self._workspace, self._original,
                                           timeout=QA_COMMAND_TIMEOUT)
                # Whatever the exit code: `pytest | tail` exits 0 with failing tests.
                self.original_output.append(f"{result.stdout}\n{result.stderr}")
            else:
                result = sandbox.run(
                    command, cwd=self._workspace, timeout=QA_COMMAND_TIMEOUT,
                    env=scrubbed_env(),
                )
            return {
                "stdout": clip_output(result.stdout, _WORKSPACE_CMD_MAX),
                "stderr": clip_output(result.stderr, _WORKSPACE_ERR_MAX),
                "returncode": result.returncode,
            }
        except subprocess.TimeoutExpired:
            return {"error": "Command timed out"}
        except Exception as e:
            return {"error": str(e)}
