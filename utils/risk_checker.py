from __future__ import annotations
import contextvars
import os
import re
import shlex
import subprocess
import logging
from dataclasses import dataclass
from typing import Optional

from utils.workspace import rel_path as _rel_path

logger = logging.getLogger(__name__)


# Set by StageInvoker for the length of each pipeline stage:
# {"task_id": ..., "db": ..., "agent": ...}. Shell runners read it so they
# can check commands without every agent passing db/task_id through.
current_task_guard: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "current_task_guard", default=None,
)


def guard_command(command: str, workspace: str, guard: Optional[dict] = None) -> Optional[str]:
    """Check *command* against the risk rules; ask a human when one matches.

    Returns None when the command may run, or a refusal message. Blocks the
    calling thread while an approval is pending. With no task context (unit
    tests, eval scripts) there is no DB to read rules from, so it allows.
    """
    g = guard if guard is not None else current_task_guard.get()
    if not g:
        return None
    violation = RiskChecker(g["db"], g["task_id"], workspace).check_command(command)
    if violation is None:
        return None
    from utils.approval_gate import request_approval
    if request_approval(g["task_id"], g.get("agent") or "agent", violation, g["db"]):
        return None
    return (
        f"Command refused by the human approval gate ({violation.description}). "
        f"Do not retry it; find another way or ask the user. Command: {command}"
    )


def _split_command(command: str) -> list[str]:
    """Split a shell command into words the way this OS's shell would.

    POSIX shlex treats backslash as an escape, which turns a Windows path like
    C:\\ws\\file.py into C:wsfile.py. On Windows, split without escapes and
    drop the quotes around quoted words instead.
    """
    if os.name != "nt":
        return shlex.split(command)
    tokens = shlex.split(command, posix=False)
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t
            for t in tokens]


@dataclass
class RiskViolation:
    description: str
    rule_id: int
    command: str


class RiskChecker:
    def __init__(self, db, task_id: str, workspace: str = ""):
        self._db = db
        self._task_id = task_id
        self._workspace = workspace
        self._rules = None  # loaded lazily and cached

    def _load_rules(self):
        if self._rules is None:
            self._rules = self._db.get_risk_rules()
        return self._rules

    def check_command(self, command: str) -> Optional[RiskViolation]:
        for rule in self._load_rules():
            if not re.search(rule["pattern"], command, re.IGNORECASE):
                continue

            # Deletion commands: skip approval only when every target is plainly
            # inside the workspace and holds no pre-existing file.
            if re.search(r"\brm\b|\brmdir\b", command, re.IGNORECASE):
                if not self._rm_needs_approval(command):
                    continue

            # git push: only require approval if target branch already exists on remote
            if re.search(r"git\s+push", rule["pattern"], re.IGNORECASE):
                if not self._branch_exists_on_remote(command):
                    continue

            return RiskViolation(
                description=rule["description"],
                rule_id=rule["rule_id"],
                command=command,
            )

        return None

    # Shell syntax that makes the real targets unknowable from the text:
    # chaining, pipes, redirects, substitution, globs, ~, $VARS. On POSIX a
    # backslash is an escape character, so it is unsafe too. On Windows
    # (commands run through cmd.exe) backslash is the path separator, while
    # %VAR% expands and ^ escapes.
    _RM_UNSAFE_SYNTAX = (
        re.compile(r"[;&|`<>*?\[~$%^\n]") if os.name == "nt"
        else re.compile(r"[;&|`<>*?\[~$\\\n]")
    )

    def _rm_needs_approval(self, command: str) -> bool:
        if not self._workspace or self._RM_UNSAFE_SYNTAX.search(command):
            return True
        try:
            tokens = _split_command(command)
        except ValueError:
            return True
        if not tokens or tokens[0] not in ("rm", "rmdir"):
            return True  # e.g. `sudo rm`, `xargs rm`
        paths = self._extract_paths_from_rm(command)
        if not paths:
            return True
        preexisting = {
            f.replace("\\", "/") for f in self._db.get_preexisting_files(self._task_id)
        }
        for p in paths:
            p = p.replace("\\", "/")
            if p.startswith("/") or re.match(r"^[A-Za-z]:", p) or p == ".." or p.startswith("../"):
                return True  # outside the workspace
            if p in (".", ""):
                if preexisting:
                    return True  # whole workspace
                continue
            prefix = p.rstrip("/") + "/"
            if any(f == p or f.startswith(prefix) for f in preexisting):
                return True
        return False

    def _extract_paths_from_rm(self, command: str) -> list:
        """Best-effort extraction of file paths from rm/rmdir commands."""
        try:
            tokens = _split_command(command)
        except ValueError:
            tokens = command.split()

        paths = []
        skip_next = False
        for i, tok in enumerate(tokens):
            if skip_next:
                skip_next = False
                continue
            if tok in ("rm", "rmdir"):
                continue
            if tok.startswith("-"):
                # flags like -rf, --recursive; skip flag-argument pairs
                if tok in ("-I", "--interactive", "-t", "--target-directory"):
                    skip_next = True
                continue
            # Normalise to a canonical relative path so comparison against the
            # workspace_files table (which stores relative paths) works regardless
            # of whether the command used an absolute path, ./rel, or bare name.
            paths.append(_rel_path(self._workspace, tok))

        return paths

    def _branch_exists_on_remote(self, command: str) -> bool:
        """Check whether the branch being pushed to already exists on the remote."""
        try:
            # Extract branch: git push [remote] [local:]branch
            tokens = _split_command(command)
            branch = None
            for i, tok in enumerate(tokens):
                if tok == "push":
                    # tokens after "push" are [remote] [refspec]
                    args = [t for t in tokens[i + 1:] if not t.startswith("-")]
                    if len(args) >= 2:
                        refspec = args[1]
                    else:
                        # `git push` / `git push origin`: pushes the upstream
                        # branch, which already exists on the remote.
                        return True
                    # Handle local:remote notation
                    branch = refspec.split(":")[-1]
                    break

            if not branch or branch == "HEAD":
                return True  # can't tell which branch — ask

            result = subprocess.run(
                ["git", "ls-remote", "--heads", "origin", branch],
                capture_output=True,
                text=True,
                cwd=self._workspace or None,
                timeout=10,
            )
            return bool(result.stdout.strip())
        except Exception as e:
            logger.warning(f"Could not check remote branch existence: {e}")
            # Default to requiring approval if we can't determine
            return True
