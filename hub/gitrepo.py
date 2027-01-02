"""Small read-only git helpers."""
from __future__ import annotations

import hashlib
import subprocess


class GitError(RuntimeError):
    pass


def git(folder: str, *args: str, timeout: int = 60) -> str:
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=folder, capture_output=True,
                           text=True, errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]} failed: {e}") from e
    if r.returncode:
        raise GitError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout


def head(folder: str) -> str:
    """The current commit, or "" outside a repository."""
    try:
        return git(folder, "rev-parse", "--verify", "HEAD").strip()
    except GitError:
        return ""


def fingerprint(folder: str) -> str:
    """Changes when a commit is made or a tracked file is edited."""
    try:
        state = head(folder) + git(folder, "diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv")
    except GitError:
        return ""
    return hashlib.sha256(state.encode("utf-8", "replace")).hexdigest()
