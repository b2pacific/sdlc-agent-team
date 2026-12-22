from __future__ import annotations
import os
import re
import shlex
import subprocess
import logging
from dataclasses import dataclass
from typing import Optional

from utils.workspace import rel_path as _rel_path

logger = logging.getLogger(__name__)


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


# `rm -rf` of nothing but Python cache folders, as a whole command of its own:
# relative paths, no quotes, globs, variables or "..".
_CACHE_DIR = r"(?:\./)?(?:[\w-][\w.-]*/)*(?:__pycache__|\.pytest_cache)/?"
_CACHE_CLEANUP_RE = re.compile(
    r"(?:^|(?<=[;\n])|(?<=&&)|(?<=\|\|))[ \t]*rm(?:[ \t]+-[rRf]+)+"
    rf"(?P<dirs>(?:[ \t]+{_CACHE_DIR})+)(?:[ \t]+2>[ \t]*/dev/null)?[ \t]*(?=$|[;\n]|&&|\|\|)"
)
_CD_RE = re.compile(r"\b(?:cd|pushd|popd)\b[ \t]*([^\s;&|]*)")


def _without_cache_cleanup(command: str, workspace: str) -> str:
    """*command* without steps that only delete Python caches in the workspace.

    Agents end test runs with `rm -rf __pycache__`; asking for approval there
    refused the whole command, tests included, when nobody was around.
    """
    if not workspace:
        return command
    for m in _CD_RE.finditer(command):      # may delete somewhere else
        if not re.fullmatch(r"[\w-][\w./-]*", m.group(1)) or ".." in m.group(1):
            return command
    root = os.path.realpath(workspace)

    def drop(m: re.Match) -> str:
        for d in m.group("dirs").split():
            full = os.path.realpath(os.path.join(root, d))
            if not full.startswith(root + os.sep):      # a link out of the workspace
                return m.group(0)
        return " "
    return _CACHE_CLEANUP_RE.sub(drop, command)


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
        risky_part = _without_cache_cleanup(command, self._workspace)
        for rule in self._load_rules():
            if not re.search(rule["pattern"], risky_part, re.IGNORECASE):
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
