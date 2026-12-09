"""Observable workspace state — the ground truth a coding run actually produced.

The coding agent's success-detection used to be "did the model emit a JSON
final message with ``success: true``". That throws away every real bit of
work whenever the SDK stream truncates mid-final-turn. This module gives
``agents.coding`` an independent signal: files written, bytes changed,
git diff vs. the original commit.

The intent is *narrow*: a tiebreaker for "is the workspace actually empty,
or did the model do real work and just fail to report cleanly?". It is
explicitly not a code-quality check.

For internal tasks (workspaces under ``WORKSPACE_DIR``) git is not
initialized — see ``agents.coding.agent``. We walk the filesystem.
For external tasks the workspace is a real repo and we already captured
``original_commit`` via ``capture_repo_state``, so we use ``git diff``.
"""
from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Mirrors the skip-set used by ``agents/coding/agent.py::_workspace_file_count``
# and ``agents/coding/llm.py::_list_workspace_files``. Centralised here so the
# resolver and the prompt-builder can't drift apart.
_SKIP_DIRS = frozenset((".git", "__pycache__", "node_modules", ".venv", "venv"))


@dataclass
class WorkspaceState:
    """Snapshot of observable workspace state after a coding run.

    All counts default to 0 / empty so callers can construct partial states
    when an inspection step fails (e.g. ``git diff`` errors on a corrupt
    repo). A partial state is safer than raising — the resolver treats
    zero-evidence as "no work done" which is the conservative default.
    """
    files_present: int = 0
    files_added_or_modified: int = 0
    bytes_written: int = 0
    has_git: bool = False
    commits_made: int = 0
    diff_summary: str = ""
    extra_paths_touched: list[str] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        """True iff *any* signal suggests real work happened.

        Used by the outcome resolver to break the tie between "model
        claimed success, parse was incomplete, did anything actually
        happen?" The resolver should treat False here as "no work" and
        flip the outcome to failed.
        """
        return (
            self.files_added_or_modified > 0
            or self.files_present > 0
            or self.commits_made > 0
            or bool(self.extra_paths_touched)
        )


def _walk_filesystem(workspace_path: str) -> tuple[int, int]:
    """Return (files_present, bytes_written) for a non-git workspace.

    Walks the tree using the same skip-set the coding agent uses so the
    counts agree with what the model "saw". Hidden files and entries
    inside skipped dirs are excluded.
    """
    files = 0
    total_bytes = 0
    try:
        for dirpath, dirnames, filenames in os.walk(workspace_path):
            dirnames[:] = [
                d for d in dirnames
                if d not in _SKIP_DIRS and not d.startswith(".")
            ]
            for name in filenames:
                if name.startswith("."):
                    continue
                files += 1
                try:
                    total_bytes += os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    # Symlink to nowhere, race on delete — count the file but skip size.
                    pass
    except OSError as e:
        logger.warning(f"workspace walk failed for {workspace_path}: {e}")
    return files, total_bytes


def _has_git(workspace_path: str) -> bool:
    return os.path.isdir(os.path.join(workspace_path, ".git"))


def _git_diff_stat(
    workspace_path: str, original_commit: str, env: dict | None = None,
) -> tuple[int, str]:
    """Return (files_changed, diff_summary) using ``git diff --stat``.

    Counts files touched between ``original_commit`` and HEAD plus the
    working tree. Survives on a freshly-rebased repo by also checking
    ``git status --porcelain`` for untracked files the diff misses.
    """
    files_changed = 0
    summary_lines: list[str] = []
    try:
        # Tracked changes against the baseline commit.
        diff = subprocess.run(
            ["git", "diff", "--stat", f"{original_commit}..HEAD"],
            cwd=workspace_path, capture_output=True, text=True,
            timeout=30, env=env,
        )
        if diff.returncode == 0 and diff.stdout.strip():
            # Last line is like " 3 files changed, 42 insertions(+), 7 deletions(-)"
            last = diff.stdout.strip().splitlines()[-1]
            summary_lines.append(last)
            # Count "X files changed" out of the summary line.
            for tok in last.split(","):
                tok = tok.strip()
                if tok.endswith("file changed") or tok.endswith("files changed"):
                    try:
                        files_changed += int(tok.split()[0])
                    except (ValueError, IndexError):
                        pass

        # Untracked / unstaged work the diff against HEAD won't include.
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=workspace_path, capture_output=True, text=True,
            timeout=30, env=env,
        )
        if status.returncode == 0:
            untracked = [
                ln for ln in status.stdout.splitlines()
                if ln.startswith("??") or ln.startswith(" M") or ln.startswith("M ")
            ]
            if untracked:
                files_changed += len(untracked)
                summary_lines.append(f"{len(untracked)} working-tree changes")
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning(f"git diff inspection failed for {workspace_path}: {e}")

    return files_changed, "; ".join(summary_lines)


def _git_commits_since(
    workspace_path: str, original_commit: str, env: dict | None = None,
) -> int:
    try:
        out = subprocess.run(
            ["git", "rev-list", "--count", f"{original_commit}..HEAD"],
            cwd=workspace_path, capture_output=True, text=True,
            timeout=15, env=env,
        )
        if out.returncode == 0:
            return int(out.stdout.strip() or "0")
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass
    return 0


def inspect_workspace_state(
    workspace_path: str,
    *,
    original_commit: str | None = None,
    extra_paths_touched: list[str] | None = None,
) -> WorkspaceState:
    """Return a ``WorkspaceState`` snapshot of *workspace_path*.

    For non-git workspaces (internal tasks): walk the filesystem and
    report ``files_present`` / ``bytes_written``. ``files_added_or_modified``
    falls back to ``files_present`` since we have no baseline to diff
    against.

    For git workspaces with a known *original_commit* (external tasks):
    use ``git diff --stat`` and ``git status --porcelain`` to compute
    real added/modified counts.

    *extra_paths_touched* is supplied by the caller from tool-call log
    analysis (e.g. ``run_command`` with shell-redirect to an absolute
    path outside the workspace). The resolver uses it as evidence that
    real work happened even when the workspace itself looks empty.
    """
    if not os.path.isdir(workspace_path):
        return WorkspaceState(extra_paths_touched=list(extra_paths_touched or []))

    files_present, bytes_written = _walk_filesystem(workspace_path)
    has_git = _has_git(workspace_path)

    state = WorkspaceState(
        files_present=files_present,
        files_added_or_modified=files_present,  # filesystem fallback
        bytes_written=bytes_written,
        has_git=has_git,
        extra_paths_touched=list(extra_paths_touched or []),
    )

    if has_git and original_commit:
        # Reuse the bot/user identity env from the coding git manager so
        # token-injected URLs work and author identity is consistent.
        try:
            from agents.coding.git_manager import _git_env
            env = _git_env()
        except Exception:
            env = None
        diff_changed, diff_summary = _git_diff_stat(workspace_path, original_commit, env=env)
        # When a git baseline is available, the diff is the authoritative
        # signal for "what changed in this run" — supersede the filesystem
        # fallback even when zero (no diff means no work, not "1 baseline
        # file that was already there").
        state.files_added_or_modified = diff_changed
        state.diff_summary = diff_summary
        state.commits_made = _git_commits_since(workspace_path, original_commit, env=env)

    return state
