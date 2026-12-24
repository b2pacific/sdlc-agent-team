"""A private clone of the user's repository for each task that changes code.

Tasks used to work directly in the user's checkout. Two tasks on one repository
switched branches and stashed files under each other, and the user's own
uncommitted work ended up in a stash.

``prepare`` clones the repository's committed state to
``workspace/_checkouts/<task_id>`` and creates the agent branch there.
``publish`` copies that branch back, so the result is a normal branch in the
user's repository. Nothing else there changes: not the files, the current
branch, the index or the stash.

A clone rather than a git worktree: a worktree commits into the user's own
``.git``, which the sandbox would have to open to agent commands (and which the
Windows sandbox can't open at all). Objects are copied, not hard-linked, so a
command in the clone can't damage the originals.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess

logger = logging.getLogger(__name__)

META_KEY = "checkout"
# Stages that write to the workspace. Pipelines without them only read, and stay
# in the user's checkout, where a review can also see uncommitted changes.
WRITING_STAGES = frozenset({"coding", "qa", "verifier"})
# Stages that read it. They get a clone only to see the work of the tasks they
# depend on, which is on branches the user hasn't checked out.
READING_STAGES = frozenset({"reviewer", "test_designer", "evidence_collector"})
_TIMEOUT = 900  # a large repository can take minutes to copy
_TMP_REMOTE = "agent-source"


class CheckoutError(RuntimeError):
    """The task can't get its own copy of the repository."""


def _git(args: list[str], cwd: str) -> subprocess.CompletedProcess:
    """Fixed git commands on the host: they need both the user's repository and the
    clone, which no sandboxed command may see together. No credentials, no hooks."""
    from utils.safe_env import trusted_git_env
    try:
        return subprocess.run(["git", *args], cwd=cwd, env=trusted_git_env(),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=_TIMEOUT)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"git {args[0]} timed out")


def _out(args: list[str], cwd: str) -> str:
    r = _git(args, cwd)
    return r.stdout.strip() if r.returncode == 0 else ""


def _must(args: list[str], cwd: str, what: str) -> str:
    r = _git(args, cwd)
    if r.returncode != 0:
        raise CheckoutError(f"{what}: {(r.stderr or r.stdout).strip()[-800:]}")
    return r.stdout.strip()


def _commit_of(repo: str, branch: str) -> str:
    return _out(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"], repo)


def info(task: dict | None) -> dict:
    meta = (task or {}).get("metadata_json")
    found = meta.get(META_KEY) if isinstance(meta, dict) else None
    return found if isinstance(found, dict) else {}


def _save(db, task_id: str, checkout: dict) -> None:
    meta = db.get_task_metadata(task_id) or {}
    meta[META_KEY] = checkout
    db.set_task_metadata(task_id, meta)


def mark_removed(task_id: str, db) -> None:
    """The clone is being deleted. Keep what other tasks need (repository and branch); if
    this task ever runs again, it starts in a new clone."""
    c = info(db.get_task(task_id))
    if not c.get("removed"):
        meta = db.get_task_metadata(task_id) or {}
        meta.pop("start_commit", None)
        db.forget_checkout(task_id, c["source"], {**meta, META_KEY: {**c, "removed": True}})


def follow(task: dict, stage_agents, db) -> dict:
    """A task that names no repository continues in the one its dependencies used.

    Returns the task, updated if so. Only when that is unambiguous: they used a single
    repository, and none left code in a folder of its own (coding merges those).
    """
    from utils.workspace import resolve_task_workspace
    # "" is an explicit "no repository"; None means nobody said. With an
    # original_commit the task already started in its own folder.
    if (task.get("workspace_path") is not None or task.get("original_commit")
            or not (WRITING_STAGES | READING_STAGES).intersection(stage_agents)):
        return task
    repos = set()
    for dep in filter(None, map(db.get_task, db.get_dependencies(task["task_id"]))):
        path = info(dep).get("source") or dep.get("workspace_path")
        if path:
            repos.add(os.path.realpath(path))
        elif os.path.isdir(os.path.join(resolve_task_workspace(dep)[0], ".git")):
            return task
    if len(repos) != 1 or not os.path.isdir(path := repos.pop()):
        return task
    db.update_task_fields(task["task_id"], workspace_path=path)
    logger.info(f"[{task['task_id']}] continuing in {path}, where its dependencies worked")
    return {**task, "workspace_path": path}


def needed(task: dict, stage_agents, db) -> bool:
    import config
    if not config.ISOLATED_CHECKOUTS:
        return False
    if not WRITING_STAGES.intersection(stage_agents) and not (
            READING_STAGES.intersection(stage_agents)
            and any(info(db.get_task(d)) for d in db.get_dependencies(task["task_id"]))):
        return False
    path = task.get("workspace_path")
    # agent_branch without a checkout: started in place by an older version.
    return bool(path and os.path.isdir(path) and (not info(task) or info(task).get("removed"))
                and not task.get("agent_branch"))


def prepare(task: dict, db, read_only: bool = False) -> None:
    """Give *task* its own clone and branch, and record both on the task.

    Leaves the task alone when its folder isn't a git repository with a commit.
    With *read_only* the clone is for looking at the work of its dependencies: that
    work counts as the change to look at, and no branch goes back to the user.
    """
    import config
    from utils.workspace import remove_tree
    task_id = task["task_id"]
    source = _out(["rev-parse", "--show-toplevel"], task["workspace_path"])
    base = _out(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], source) if source else ""
    if not base:
        logger.info(f"[{task_id}] {task['workspace_path']} has no commits to clone; working in place")
        return
    source = os.path.realpath(source)
    dest = os.path.join(os.path.realpath(config.WORKSPACE_DIR), "_checkouts", task_id)
    if os.path.lexists(dest):
        # Not recorded on the task, so it is left from a crashed or older run.
        # It may hold work, so move it aside instead of deleting it.
        n = 1
        while os.path.lexists(f"{dest}.old{n}"):
            n += 1
        os.rename(dest, f"{dest}.old{n}")
        logger.warning(f"[{task_id}] moved an earlier checkout to {dest}.old{n}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        original_branch = _clone(source, dest)
        cloned = _must(["rev-parse", "HEAD"], dest, "reading the starting commit failed")
        parts = db.get_parts(task_id)
        deps = db.get_dependencies(task_id)
        _merge_dependencies([d for d in deps if d not in parts], source, dest, db)
        before_parts = _must(["rev-parse", "HEAD"], dest, "reading the starting commit failed")
        _merge_dependencies([d for d in deps if d in parts], source, dest, db)
        branch = _new_branch(task, source, dest)
        start = _must(["rev-parse", "HEAD"], dest, "reading the starting commit failed")
    except CheckoutError:
        if os.path.isdir(dest):
            remove_tree(dest)       # ours, made a moment ago
        raise

    notes = []
    if _out(["status", "--porcelain"], source):
        notes.append(f"Uncommitted changes in {source} are not included: the task started "
                     f"from commit {base[:8]}. They were left untouched.")
    if os.path.exists(os.path.join(dest, ".gitmodules")):
        notes.append("The repository uses submodules, which are not checked out for the task.")
    checkout = {"source": source, "path": dest, "branch": branch, "published": "", "notes": notes,
                "read_only": read_only}
    with db.transact():
        # A task that was split answers for its parts too: all of their work counts as
        # its change and gets checked, but a retry only undoes its own (start_commit).
        db.update_task_fields(task_id, workspace_path=dest, original_branch=original_branch,
                              original_commit=(cloned if read_only
                                               else before_parts if parts else start),
                              agent_branch=branch)
        _save(db, task_id, checkout)
        if parts:
            db.set_task_metadata(
                task_id, {**db.get_task_metadata(task_id), "start_commit": start})
    logger.info(f"[{task_id}] working on {branch} in {dest}, a copy of {source}")


def _clone(source: str, dest: str) -> str:
    """Clone *source* with its branches and remotes; returns the branch it was on."""
    _must(["clone", "--quiet", "--no-hardlinks", "--origin", _TMP_REMOTE, source, dest],
          os.path.dirname(dest), f"copying {source} failed")
    current = _out(["rev-parse", "--abbrev-ref", "HEAD"], dest) or "HEAD"
    _must(["fetch", "--quiet", "--update-head-ok", _TMP_REMOTE,
           "+refs/heads/*:refs/heads/*", "+refs/remotes/*:refs/remotes/*"],
          dest, f"copying the branches of {source} failed")
    _must(["remote", "remove", _TMP_REMOTE], dest, "removing the temporary remote failed")
    for name in _out(["remote"], source).split():
        # config, not `remote get-url`, which applies the user's insteadOf rules.
        url = _out(["config", "--get", f"remote.{name}.url"], source)
        if url:
            _must(["remote", "add", name, url], dest, f"adding the remote {name} failed")
    return current


def _merge_dependencies(deps: list[str], source: str, dest: str, db) -> None:
    """Start from the work of the tasks this one depends on in the same repository."""
    for dep_id in deps:
        dep = info(db.get_task(dep_id))
        if dep.get("source") != source:
            continue
        origin = source if _commit_of(source, dep["branch"]) else dep["path"]
        if dep.get("removed") and origin != source:
            done = dep.get("published")
            if done and _git(["merge-base", "--is-ancestor", done, "HEAD"], dest).returncode == 0:
                continue        # merged, and the branch deleted afterwards
            raise CheckoutError(f"the branch {dep['branch']} with the work of {dep_id} is no "
                                f"longer in {source}. If that work is already in the current "
                                f"branch, remove the dependency on {dep_id}.")
        _must(["fetch", "--quiet", origin, f"refs/heads/{dep['branch']}"], dest,
              f"reading the work of {dep_id} failed")
        r = _git(["merge", "--quiet", "--no-edit", "-m", f"Merge {dep['branch']} ({dep_id})",
                  "FETCH_HEAD"], dest)
        if r.returncode != 0:
            files = _out(["diff", "--name-only", "--diff-filter=U"], dest).split("\n")
            raise CheckoutError(
                f"the work of {dep_id} (branch {dep['branch']}) doesn't merge cleanly into the "
                f"starting point of this task. Conflicts: {', '.join(f for f in files if f) or r.stderr.strip()[-300:]}. "
                f"Merge it into the current branch of {source}, then resume.")


def _new_branch(task: dict, source: str, dest: str) -> str:
    from utils.workspace import pick_branch_name
    base = name = pick_branch_name(task.get("description", ""), task["task_id"])
    n = 2
    while _commit_of(source, name) or _commit_of(dest, name):
        name = f"{base}-{n}"
        n += 1
    _must(["checkout", "--quiet", "-b", name], dest, f"creating the branch {name} failed")
    return name


def publish(task_id: str, db) -> dict:
    """Copy the task's branch into the user's repository and return what to report.

    Safe to call again after more work. A branch that someone else changed since
    the last call is never overwritten. Returns {} for a task without a checkout.
    """
    c = dict(info(db.get_task(task_id)))
    if not c or c.get("removed"):
        return {}
    source, path, branch = c["source"], c["path"], c["branch"]
    report = {"repo": source, "branch": branch, "path": path, "notes": list(c.get("notes") or [])}
    start = (db.get_task(task_id) or {}).get("original_commit")
    head = _commit_of(path, branch)
    if c.get("read_only"):
        return {**report, "published": False}
    if not head or (head == start and not c.get("published")):
        return {**report, "published": False}       # nothing was committed
    theirs = _commit_of(source, branch)
    if theirs == head:
        problem = ""
    elif theirs and theirs != c.get("published"):
        problem = f"the branch {branch} in {source} was changed by someone else"
    else:
        # git itself refuses to update a branch that is checked out.
        r = _git(["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", path,
                  f"+refs/heads/{branch}:refs/heads/{branch}"], source)
        problem = (r.stderr or r.stdout).strip()[-300:] if r.returncode else ""
    if problem:
        logger.warning(f"[{task_id}] could not copy {branch} to {source}: {problem}")
        report["notes"].append(f"The result was not copied to {source}: {problem}. "
                               f"It is on the branch {branch} in {path}.")
        return {**report, "published": False}
    if c.get("published") != head:
        _save(db, task_id, {**c, "published": head})
        logger.info(f"[{task_id}] result is on branch {branch} in {source}")
    return {**report, "published": True}


def localise(task: dict) -> dict:
    """*task* with mentions of the user's repository pointing at the clone.

    Descriptions often name the repository by its absolute path. Agents that
    followed it would read the user's files instead of the ones they are changing.
    """
    c = info(task)
    if not c or c.get("removed") or not task.get("description"):
        return task
    home = os.path.expanduser("~")
    names = {c["source"]}
    if c["source"].startswith(home + os.sep):
        names.add("~" + c["source"][len(home):])
    text = task["description"]
    for name in names:
        text = re.sub(rf"(?<![\w/]){re.escape(name)}(?![\w-]|\.\w)", lambda _: c["path"], text)
    start = task.get("original_commit")
    if c.get("read_only") and start:
        # Without this an agent has to guess which part of the repository is meant.
        note = (f"\n\nThe work of the tasks this one depends on is in {c['path']}. "
                f"To see what they changed: git diff {start} HEAD")
        text = text if text.endswith(note) else text + note
    return {**task, "description": text}
