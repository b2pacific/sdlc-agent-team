from __future__ import annotations
import re
import shlex
import subprocess
import logging
from dataclasses import dataclass
from typing import Optional

from utils.workspace import rel_path as _rel_path

logger = logging.getLogger(__name__)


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

            # Deletion commands: only require approval if a pre-existing file is targeted
            if re.search(r"\brm\b|\brmdir\b", command, re.IGNORECASE):
                paths = self._extract_paths_from_rm(command)
                if paths:
                    preexisting = self._db.get_preexisting_files(self._task_id)
                    if not any(p in preexisting for p in paths):
                        continue  # all targets are agent-created — skip approval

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

    def _extract_paths_from_rm(self, command: str) -> list:
        """Best-effort extraction of file paths from rm/rmdir commands."""
        try:
            tokens = shlex.split(command)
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
            tokens = shlex.split(command)
            branch = None
            for i, tok in enumerate(tokens):
                if tok == "push":
                    # tokens after "push" are [remote] [refspec]
                    args = [t for t in tokens[i + 1:] if not t.startswith("-")]
                    if len(args) >= 2:
                        refspec = args[1]
                    elif len(args) == 1:
                        refspec = args[0]
                    else:
                        return False
                    # Handle local:remote notation
                    branch = refspec.split(":")[-1]
                    break

            if not branch:
                return False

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
