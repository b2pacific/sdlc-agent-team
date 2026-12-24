from __future__ import annotations
import logging
import os
import subprocess
import tempfile
from typing import Optional

from config import (
    GITHUB_TOKEN, GIT_AUTHOR_NAME, GIT_AUTHOR_EMAIL, GIT_IDENTITY,
)
from utils.model_router import model_for

logger = logging.getLogger(__name__)

_GIT_CONFIG_FILE: Optional[str] = None


def _ensure_git_config() -> Optional[str]:
    global _GIT_CONFIG_FILE
    if not GITHUB_TOKEN:
        return None
    if _GIT_CONFIG_FILE and os.path.exists(_GIT_CONFIG_FILE):
        return _GIT_CONFIG_FILE
    auth_prefix = f"https://x-access-token:{GITHUB_TOKEN}@github.com/"
    content = (
        "[credential]\n"
        "\thelper = \n\n"
        f'[url "{auth_prefix}"]\n'
        "\tinsteadOf = https://github.com/\n"
        "\tinsteadOf = git@github.com:\n"
        "\tinsteadOf = ssh://git@github.com/\n"
    )
    fd, path = tempfile.mkstemp(prefix="agent-gitconfig-", suffix=".cfg")
    with os.fdopen(fd, "w") as f:
        f.write(content)
    _GIT_CONFIG_FILE = path
    return path


def _git_env() -> dict:
    if GIT_IDENTITY == "user":
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                    "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            env.pop(key, None)
        return _disable_hooks(env)

    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": GIT_AUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": GIT_AUTHOR_EMAIL,
        "GIT_COMMITTER_NAME": GIT_AUTHOR_NAME,
        "GIT_COMMITTER_EMAIL": GIT_AUTHOR_EMAIL,
        "GH_TOKEN": GITHUB_TOKEN,
        "GITHUB_TOKEN": GITHUB_TOKEN,
        "GIT_TERMINAL_PROMPT": "0",
    })
    config_path = _ensure_git_config()
    if config_path:
        env["GIT_CONFIG_GLOBAL"] = config_path
    for key in list(env):
        if key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_") or key == "GIT_CONFIG_COUNT":
            del env[key]
    return _disable_hooks(env)


def _disable_hooks(env: dict) -> dict:
    """Never let repository config make credentialed git execute programs.

    Agents can write into the workspace, so a hook, ``fsmonitor`` command or
    gpg program planted in the repo would otherwise run with the credentials
    this env carries. See ``utils.safe_env.GIT_SAFETY_OVERRIDES``.
    """
    from utils.safe_env import apply_git_safety
    return apply_git_safety(env)


def _local_git_env() -> dict:
    """Env for local git operations: no credentials, execution vectors off."""
    from utils.safe_env import trusted_git_env
    return trusted_git_env()


_GIT_TIMEOUT = 120  # seconds — a local git op should never take this long


def _run(cmd: list, cwd=None, env=None):
    """Run a *local* git command inside the command sandbox.

    ``cmd`` is an argument list, never a shell string: commit messages and
    branch names come from the LLM, and quotes, backticks or $(...) in them must
    stay plain text. Local git ops never need credentials, so they default to
    ``_local_git_env()`` and run sandboxed: even if something in the repo makes
    git execute a program, it is confined and has no secrets to leak.
    """
    from utils import sandbox
    try:
        return sandbox.run(
            cmd, cwd=cwd or os.getcwd(),
            timeout=_GIT_TIMEOUT, env=env if env is not None else _local_git_env(),
            trusted=True,
        )
    except subprocess.TimeoutExpired as e:
        # Preserve the CompletedProcess contract so callers that inspect
        # returncode see a failure rather than an unhandled exception.
        return subprocess.CompletedProcess(
            cmd, returncode=124, stdout=(e.stdout or ""),
            stderr=f"git command timed out after {_GIT_TIMEOUT}s",
        )


def _generate_commit_message(task_id: str, description: str, diff: str) -> str:
    """Use the LLM to produce a conventional-commit one-liner from the staged diff."""
    try:
        from utils.llm_client import call_llm
        diff_excerpt = diff[:3000] if len(diff) > 3000 else diff
        prompt = (
            f"Write a single-line git commit message in conventional-commit format "
            f"(e.g. 'feat: add DD APM tracing middleware to iam-proxy') for the "
            f"following change.\n\n"
            f"Task: {description or task_id}\n\n"
            f"Diff (truncated):\n{diff_excerpt}\n\n"
            f"Rules:\n"
            f"- One line only, no period at end\n"
            f"- Use type prefix: feat, fix, refactor, docs, test, chore\n"
            f"- Be specific: name the component/module changed\n"
            f"- Max 72 characters\n"
            f"Output ONLY the commit message, nothing else."
        )
        msg = call_llm(
            [{"role": "user", "content": prompt}],
            model=model_for("commit_message"),
            agent="commit_message",
        ).strip().strip('"').strip("'")
        # Guard: if LLM returns multi-line or something weird, take first line
        msg = msg.splitlines()[0].strip() if msg else ""
        if msg:
            return msg
    except Exception as e:
        logger.warning(f"LLM commit message generation failed ({e}), using fallback")
    return f"chore({task_id}): apply agent changes"


def commit_changes(task_id, workspace, branch_name=None, task_description: str = "",
                   message: str = ""):
    """Commit everything in *workspace*. Without a *message* a model writes one."""
    env = _local_git_env()
    _run(["git", "add", "-A"], cwd=workspace, env=env)

    diff = _run(["git", "diff", "--cached", "--no-ext-diff", "--no-textconv"], cwd=workspace, env=env)
    if not diff.stdout.strip():
        logger.info(f"No changes to commit for {task_id}")
        return

    lines = str(message or "").strip().splitlines()
    msg = (lines[0].strip()[:100] if lines
           else _generate_commit_message(task_id, task_description, diff.stdout))
    # argv form: the message is LLM-written and must never reach a shell.
    result = _run(["git", "commit", "-m", msg], cwd=workspace, env=env)
    if result.returncode != 0:
        logger.error(f"Git commit failed for {task_id}: {result.stderr}")
    else:
        logger.info(f"Committed changes for {task_id}: {msg}")


_DEFAULT_GITIGNORE = (
    ".venv/\nvenv/\n__pycache__/\n*.pyc\n.pytest_cache/\nnode_modules/\n"
    ".DS_Store\n"
)


def ensure_workspace_repo(workspace) -> str | None:
    """Make an internal task workspace its own git repository.

    Internal workspaces live under the orchestrator's own checkout. Without a
    repo of their own, git walked up into *that* repo, where ``workspace/`` is
    ignored, so agent work was never committed ("No changes to commit"); and
    ``git add -A`` would have staged the user's own uncommitted project changes.

    Creates the repo (default branch ``main``) with a ``.gitignore`` and a
    baseline commit when ``workspace/.git`` is missing. Returns HEAD, or None
    if git failed.
    """
    env = _local_git_env()
    if not os.path.exists(os.path.join(workspace, ".git")):
        init = _run(["git", "init", "-q", "-b", "main"], cwd=workspace, env=env)
        if init.returncode != 0:
            logger.warning(f"git init failed in {workspace}: {init.stderr or init.stdout}")
            return None
        gi = os.path.join(workspace, ".gitignore")
        if not os.path.exists(gi):
            with open(gi, "w") as f:
                f.write(_DEFAULT_GITIGNORE)
        _run(["git", "add", "-A"], cwd=workspace, env=env)
        base = _run(["git", "commit", "-q", "--allow-empty", "-m", "workspace baseline"],
                    cwd=workspace, env=env)
        if base.returncode != 0:
            logger.warning(f"baseline commit failed in {workspace}: {base.stderr or base.stdout}")
            return None
        logger.info(f"Initialised task repository in {workspace}")
    head = _run(["git", "rev-parse", "HEAD"], cwd=workspace, env=env)
    return head.stdout.strip() if head.returncode == 0 else None


def capture_repo_state(workspace) -> tuple[str | None, str | None]:
    env = _local_git_env()
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=workspace, env=env)
    commit = _run(["git", "rev-parse", "HEAD"], cwd=workspace, env=env)
    return (
        branch.stdout.strip() if branch.returncode == 0 else None,
        commit.stdout.strip() if commit.returncode == 0 else None,
    )


def branch_exists(workspace, name) -> bool:
    env = _local_git_env()
    res = _run(["git", "rev-parse", "--verify", "--quiet", name], cwd=workspace, env=env)
    return res.returncode == 0


def _find_stash_ref(workspace, label, env) -> str | None:
    result = _run(["git", "stash", "list", "--format=%gd %s"], cwd=workspace, env=env)
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2 and parts[1].strip() == label:
            return parts[0].strip()
    return None


def unstash_preexisting_changes(workspace, task_id) -> bool:
    env = _local_git_env()
    label = f"agent-preexisting-{task_id}"
    ref = _find_stash_ref(workspace, label, env)
    if ref is None:
        return False

    pop = _run(["git", "stash", "pop", ref], cwd=workspace, env=env)
    if pop.returncode != 0:
        logger.warning(
            f"Failed to pop stash {ref!r} (label={label!r}) in {workspace}: "
            f"{pop.stderr or pop.stdout}. "
            f"The stash entry is still present — recover manually with: "
            f"git stash pop {ref}"
        )
        return False

    logger.info(f"Restored pre-existing changes from stash {ref!r} in {workspace}")
    return True


def stash_preexisting_changes(workspace, task_id) -> str | None:
    env = _local_git_env()
    status = _run(["git", "status", "--porcelain"], cwd=workspace, env=env)
    if status.returncode != 0:
        return None
    if not status.stdout.strip():
        return None

    label = f"agent-preexisting-{task_id}"

    if _find_stash_ref(workspace, label, env) is not None:
        raise RuntimeError(
            f"A stash with label '{label}' already exists in {workspace}. "
            f"This usually means a previous pipeline run crashed before the "
            f"stash was restored. Recover the prior stash manually:\n"
            f"  cd {workspace}\n"
            f"  git stash list             # locate the entry for '{label}'\n"
            f"  git stash pop stash@{{N}}  # restore it onto your branch\n"
            f"Then retry the task."
        )

    stash = _run(
        ["git", "stash", "push", "--include-untracked", "-m", label],
        cwd=workspace, env=env,
    )
    if stash.returncode != 0:
        raise RuntimeError(
            f"git stash failed in {workspace} (label={label!r}): "
            f"{stash.stderr or stash.stdout}. Refusing to create agent branch "
            f"while uncommitted changes are still in the working tree."
        )

    combined = (stash.stdout + stash.stderr).lower()
    if "no local changes" in combined:
        return None

    logger.info(f"Stashed pre-existing changes in {workspace} as {label!r}")
    return (
        f"Pre-existing uncommitted changes detected in {workspace} before "
        f"branching; stashed as '{label}'. Recover with:\n"
        f"  cd {workspace}\n"
        f"  git stash list             # find the stash@{{N}} for label '{label}'\n"
        f"  git stash pop stash@{{N}}  # restore the changes onto your branch"
    )


def create_agent_branch(workspace, base_name) -> str:
    env = _local_git_env()
    name = base_name
    suffix = 2
    while branch_exists(workspace, name):
        name = f"{base_name}-{suffix}"
        suffix += 1
    res = _run(["git", "checkout", "-b", name], cwd=workspace, env=env)
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to create agent branch '{name}': {res.stderr or res.stdout}"
        )
    logger.info(f"Created agent branch: {name}")
    return name


def stash_and_reset(workspace, original_commit, retry_count):
    env = _local_git_env()
    label = f"agent-retry-{retry_count}"
    stash = _run(
        ["git", "stash", "push", "--include-untracked", "-m", label],
        cwd=workspace, env=env,
    )
    if stash.returncode != 0:
        if "No local changes" not in (stash.stdout + stash.stderr):
            logger.warning(
                f"git stash failed in {workspace}: {stash.stderr or stash.stdout}"
            )

    if not original_commit:
        logger.warning(
            f"stash_and_reset: no original_commit recorded for {workspace}, "
            f"skipping reset"
        )
        return

    reset = _run(["git", "reset", "--hard", original_commit], cwd=workspace, env=env)
    if reset.returncode != 0:
        logger.error(
            f"git reset --hard {original_commit} failed in {workspace}: "
            f"{reset.stderr or reset.stdout}"
        )
    else:
        logger.info(f"Reset {workspace} to {original_commit[:8]} (stash: {label})")
