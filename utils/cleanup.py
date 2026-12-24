"""Frees the disk space of tasks that finished a while ago (CLEANUP_AFTER_DAYS).

Two things are deleted:
- packages installed for a workspace (SANDBOX_STATE_DIR) that nothing has used since then.
  They are installed again when needed;
- the clone of a finished task (``workspace/_checkouts/<task>``), once everything in it
  is also in the user's own repository.

Never deleted: ``workspace/<task>`` of a task without a repository, which is the only copy
of its result, and anything this module can't account for.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timezone

from utils import checkout, sandbox
from utils.task_status import FAILURE_TERMINAL_STATUSES, SUCCESS_TERMINAL_STATUSES

logger = logging.getLogger(__name__)

_FINISHED = SUCCESS_TERMINAL_STATUSES | FAILURE_TERMINAL_STATUSES


def run(db, busy=lambda task_id: False, dry_run: bool = False) -> list[str]:
    """Delete what is no longer needed; returns the folders (with *dry_run*, only that)."""
    import config
    if config.CLEANUP_AFTER_DAYS <= 0:
        return []
    before = time.time() - config.CLEANUP_AFTER_DAYS * 86400
    gone, freed = [], 0
    for path, delete in [*_checkouts(db, busy, before), *_packages(db, before)]:
        size = _size(path)
        if not dry_run:
            try:
                delete()
            except OSError as e:
                logger.warning(f"Clean-up: could not delete {path}: {e}")
                continue
        gone.append(path)
        freed += size
    if gone:
        logger.info(f"Clean-up: {'would free' if dry_run else 'freed'} {freed / 1e6:.0f} MB "
                    f"in {len(gone)} folder(s) unused for {config.CLEANUP_AFTER_DAYS} days")
    return gone


def _checkouts(db, busy, before: float):
    import config
    root = os.path.join(os.path.realpath(config.WORKSPACE_DIR), "_checkouts")
    for task_id in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        path = os.path.join(root, task_id)
        task = db.get_task(task_id)
        c = checkout.info(task)
        if (not c or os.path.islink(path) or os.path.realpath(c.get("path") or "") != path
                or busy(task_id)):
            continue
        if not c.get("removed"):    # else an earlier run was interrupted while deleting
            if task["status"] not in _FINISHED or _changed(task) > before:
                continue
            try:
                why = _still_needed(task, c, db)
            except (OSError, ValueError) as e:
                why = f"could not check it ({e})"
            if why:
                logger.info(f"Clean-up: keeping {path}: {why}")
                continue

        def delete(task_id=task_id, path=path):
            from utils.workspace import remove_tree
            checkout.mark_removed(task_id, db)
            remove_tree(path)
            sandbox.remove_state(path)
        yield path, delete


def _changed(task: dict) -> float:
    at = datetime.fromisoformat(task["updated_at"])
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def _still_needed(task: dict, c: dict, db) -> str:
    """Why this clone must stay, or ""."""
    import config
    from agents.delivery import followup
    if config.PR_FOLLOWUP_ENABLED and followup.info(task).get("open"):
        return "its pull request is open"
    if db.has_unfinished_dependents(task["task_id"], [str(s.value) for s in _FINISHED]):
        return "another task builds on it"
    path, source = c["path"], c["source"]

    def git(args, cwd):
        r = checkout._git(args, cwd)
        return r.stdout.strip() if r.returncode == 0 else None
    if not os.path.isdir(source) or git(["rev-parse", "--git-dir"], source) is None:
        return f"{source} is gone, so this may be the only copy"
    dirty = git(["status", "--porcelain"], path)
    if dirty is None or dirty:
        return "it has uncommitted changes"
    if task["status"] not in SUCCESS_TERMINAL_STATUSES and git(["stash", "list"], path) != "":
        return "it holds earlier attempts of a task that didn't succeed"
    tips = git(["for-each-ref", "--format=%(objectname)", "refs/heads"], path)
    head = git(["rev-parse", "HEAD"], path)
    if not tips or not head:
        return "its branches can't be read"
    for commit in {*tips.split(), head} - {c.get("published")}:
        if git(["cat-file", "-e", f"{commit}^{{commit}}"], source) is None:
            return f"commit {commit[:8]} is not in {source}"
    return ""


def _packages(db, before: float):
    import config
    from utils.workspace import resolve_task_workspace
    root = os.path.realpath(config.SANDBOX_STATE_DIR)
    if not os.path.isdir(root):
        return
    in_use = {sandbox._state_path(resolve_task_workspace(t)[0])
              for t in db.get_tasks_not_in([str(s.value) for s in _FINISHED])}
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if (re.fullmatch(r"[0-9a-f]{16}", name) and path not in in_use
                and os.path.isdir(path) and not os.path.islink(path)
                and os.path.getmtime(path) < before):       # touched on every use
            yield path, lambda path=path: sandbox.remove_state_path(path)


def _size(path: str) -> int:
    total = 0
    for folder, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(folder, f)).st_size
            except OSError:
                pass
    return total
