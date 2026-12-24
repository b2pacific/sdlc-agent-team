from __future__ import annotations
import os
import re
import shutil
import stat
import subprocess
import sys

from config import BASE_DIR, RELATED_CONTEXT_MAX_CHARS, WORKSPACE_DIR

_MAX_FILE_BYTES = 50_000
_MAX_TOTAL_BYTES = 400_000  # safety-net aggregate cap across all files
_SKIP_DIRS = {"__pycache__", "node_modules", ".git", ".venv", "venv"}
_TEST_PREFIXES = ("test_",)
_TEST_SUFFIXES = ("_test.py", ".test.js", ".test.ts", ".spec.js", ".spec.ts")

# Absolute-path detection for external workspaces. macOS-friendly: /Users,
# /opt, /home, /private, /tmp, /var, plus a leading-tilde form. Stops at
# whitespace or any of: , ; ) ] " '
_ABSOLUTE_PATH_RE = re.compile(
    r"""(?<![\w/])           # not preceded by a word char or /
        (~|/(?:Users|opt|home|private|tmp|var|srv|mnt))   # rooted prefix
        (?:/[^\s,;)\]"'`]+)? # optional tail
    """,
    re.VERBOSE,
)

_BRANCH_TYPE_RULES = (
    ("feature",  re.compile(r"\b(add|new|implement|create|build|introduce|support|integrat\w*|enable|set.?up|wire|instrument)\b", re.IGNORECASE)),
    ("fix",      re.compile(r"\b(fix|bug|error|crash|broken|incorrect|patch)\b", re.IGNORECASE)),
    ("refactor", re.compile(r"\b(refactor|cleanup|reorganis[ez]e|simplify|rename)\b", re.IGNORECASE)),
    ("docs",     re.compile(r"\b(doc|docs|documentation|readme|comment)\b", re.IGNORECASE)),
)


def rel_path(workspace_root: str, path: str) -> str:
    """Normalise *path* to a canonical relative path anchored at *workspace_root*.

    Handles:
    - Absolute paths inside the workspace  (/abs/workspace/file.py → file.py)
    - Explicit relative prefixes            (./file.py → file.py)
    - Already-relative paths               (file.py → file.py)

    Paths that resolve outside *workspace_root* (via ``..`` escape) are returned
    as-is (no normalisation) so the caller can decide how to handle them;
    they will simply not match any pre-existing-file entry.

    Args:
        workspace_root: Absolute path to the task workspace directory.
        path:           Raw path token to normalise (may be absolute or relative).

    Returns:
        A normalised relative path string (POSIX separators).
    """
    if not workspace_root:
        # No workspace known — strip leading ./ at minimum
        return os.path.normpath(path)

    if os.path.isabs(path):
        try:
            return os.path.relpath(path, workspace_root)
        except ValueError:
            return path  # different drive on Windows — can't relativise
    else:
        # Resolve relative to workspace root so `./foo/../bar` → `bar`
        resolved = os.path.normpath(os.path.join(workspace_root, path))
        try:
            rel = os.path.relpath(resolved, workspace_root)
        except ValueError:
            return path
        # Reject paths that escape the workspace (start with ..)
        if rel.startswith(".."):
            return path
        return rel


def remove_tree(path: str) -> None:
    """``shutil.rmtree`` that also deletes read-only files on Windows: git marks its
    objects read-only, and Windows refuses to delete those."""
    def retry(func, target, _exc):
        if os.name != "nt" or os.path.islink(target):
            raise
        os.chmod(target, stat.S_IWRITE)
        func(target)
    shutil.rmtree(path, **{"onexc" if sys.version_info >= (3, 12) else "onerror": retry})


def _git_root_for(path: str) -> str | None:
    """Walk up from *path* looking for a `.git` directory. Returns the
    ancestor that contains it, or None.
    """
    cur = path
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while cur and cur != os.path.dirname(cur):  # stop at filesystem root
        if os.path.isdir(os.path.join(cur, ".git")):
            return cur
        cur = os.path.dirname(cur)
    return None


def detect_external_workspace(description: str) -> str | None:
    """Scan a task description for an absolute path that points to a real git
    repository outside the ai-agents tree. Returns the resolved absolute path
    of the repo root or None when no candidate qualifies.

    The path may point at the repo itself or at a file/subdir inside it —
    we walk up to find the enclosing `.git`. The result must:
      1. Be a real directory containing a `.git` subdir
      2. Resolve to somewhere *outside* BASE_DIR — so an agent never
         accidentally targets its own source tree
    """
    if not description:
        return None
    base_real = os.path.realpath(BASE_DIR)

    for match in _ABSOLUTE_PATH_RE.finditer(description):
        candidate = match.group(0).rstrip(".,;:)]}")
        if candidate.startswith("~"):
            candidate = os.path.expanduser(candidate)
        if not os.path.exists(candidate):
            continue
        repo_root = _git_root_for(os.path.realpath(candidate))
        if repo_root is None:
            continue
        # Foot-gun guard: never let a task target the agents repo itself.
        if repo_root == base_real or repo_root.startswith(base_real + os.sep):
            continue
        return repo_root

    return None


def resolve_task_workspace(task: dict) -> tuple[str, bool]:
    """Return (workspace_path, is_external) for a task row.

    External tasks operate inside a user-specified repo anywhere on the
    machine; internal tasks use the per-task subdir under WORKSPACE_DIR.
    """
    if task and task.get("workspace_path"):
        return task["workspace_path"], True
    return os.path.join(WORKSPACE_DIR, task["task_id"]), False


def pick_branch_name(description: str, task_id: str) -> str:
    """Heuristic: classify the task and return `<type>/<slug>`.

    The slug is derived from task_id (already user-chosen and short).
    Branch-name uniqueness against the actual repo is enforced by the
    builder's git_manager when it creates the branch.
    """
    text = description or ""
    branch_type = "chore"
    for name, regex in _BRANCH_TYPE_RULES:
        if regex.search(text):
            branch_type = name
            break
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", task_id).strip("-").lower() or "task"
    return f"{branch_type}/{slug}"

# Plan step types that explicitly create or modify files in the workspace.
# Run-command / clone-repo / read-file / test steps are not included because
# they don't carry a `path` we can attribute the change to.
def safe_relative_path(path: str) -> bool:
    """Return True iff *path* is safe to use as a workspace-relative file path.

    Rejects:
      - Absolute paths  (starts with ``/`` or ``~``)
      - Windows drive letters  (``C:\\``, ``C:/``)
      - Any component that resolves outside the workspace via ``..``

    Accepts ordinary relative paths like ``src/app.py`` or ``Makefile``.
    """
    if not path or not isinstance(path, str):
        return False
    # Absolute POSIX / tilde
    if path.startswith("/") or path.startswith("~"):
        return False
    # Windows absolute  (C:\ or C:/)
    if len(path) >= 3 and path[1] == ":" and path[2] in ("/", "\\"):
        return False
    # Normalise separators and check for .. escape
    import posixpath
    normalised = posixpath.normpath(path.replace("\\", "/"))
    if normalised.startswith(".."):
        return False
    return True


FILE_EDIT_STEP_TYPES = frozenset({"create_file", "edit_file", "replace_in_file"})


def plan_touched_paths(plan_steps) -> set[str]:
    """Return the set of file paths the plan explicitly created or modified."""
    paths: set[str] = set()
    for step in plan_steps or []:
        if not isinstance(step, dict):
            continue
        if step.get("type") in FILE_EDIT_STEP_TYPES:
            p = (step.get("inputs") or {}).get("path")
            if p:
                paths.add(p)
    return paths


def filter_workspace_to_plan(workspace_files: dict, plan_steps) -> dict:
    """Filter `workspace_files` down to paths the plan touched.

    Falls back to the original dict when the plan has no file-edit steps
    (e.g. pure run_command plans whose effects we can't characterize), or when
    the touched set doesn't intersect the workspace at all (defensive — better
    to send everything than to send nothing).
    """
    touched = plan_touched_paths(plan_steps)
    if not touched:
        return workspace_files
    filtered = {p: c for p, c in workspace_files.items() if p in touched}
    return filtered if filtered else workspace_files


def git_touched_files(workspace: str, base_commit: str) -> set[str]:
    """Workspace-relative paths changed since *base_commit*, new files included.

    Empty when git can't answer (no repo, unknown commit)."""
    from utils.safe_env import trusted_git_env
    touched: set[str] = set()
    for args in (
        ["diff", "--name-only", "--relative", "--no-ext-diff", "-z", base_commit],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        try:
            res = subprocess.run(["git", *args], cwd=workspace, capture_output=True,
                                 text=True, timeout=30, env=trusted_git_env())
        except (subprocess.TimeoutExpired, OSError):
            return set()
        if res.returncode != 0:
            return set()
        touched.update(p for p in res.stdout.split("\0") if p)
    return touched


def has_uncommitted_changes(workspace: str) -> bool:
    """False too when git can't answer."""
    from utils.safe_env import trusted_git_env
    try:
        r = subprocess.run(["git", "status", "--porcelain"], cwd=workspace, capture_output=True,
                           text=True, timeout=60, env=trusted_git_env())
    except (subprocess.TimeoutExpired, OSError):
        return False
    return r.returncode == 0 and bool(r.stdout.strip())


def task_touched_files(task: dict) -> set[str]:
    """Files the agents changed for *task*. Empty when there is no baseline."""
    base = task.get("original_commit") if isinstance(task, dict) else None
    if not base:
        return set()
    return git_touched_files(resolve_task_workspace(task)[0], base)


def _is_test_file(path: str) -> bool:
    name = os.path.basename(path)
    return name.startswith(_TEST_PREFIXES) or name.endswith(_TEST_SUFFIXES)


def read_task_files(task: dict, include_tests: bool = False) -> dict:
    """The files a one-shot stage needs for *task*: what changed, plus context.

    Every changed file comes first. Unchanged files fill up to
    RELATED_CONTEXT_MAX_CHARS, nearest the changes and smallest first, so a
    small project is still sent whole while a large repo isn't. With no known
    changes (testing existing code) this is read_workspace_files.
    """
    workspace, _ = resolve_task_workspace(task)
    touched = task_touched_files(task)
    if not include_tests:
        touched = {p for p in touched if not _is_test_file(p)}
    changed: dict[str, str] = {}
    total = 0
    for path in sorted(touched):
        if any(part in _SKIP_DIRS or part.startswith(".") for part in path.split("/")):
            continue
        try:
            with open(os.path.join(workspace, path), errors="replace") as f:
                content = f.read(_MAX_FILE_BYTES)
        except OSError:
            continue        # deleted, or not a regular file
        if total + len(content) > _MAX_TOTAL_BYTES:
            break
        changed[path] = content
        total += len(content)
    everything = read_workspace_files(workspace, include_tests=include_tests)
    if not changed:
        return everything
    near = {os.path.dirname(p) for p in changed}
    others = sorted(
        ((p, c) for p, c in everything.items() if p not in changed),
        key=lambda item: (os.path.dirname(item[0]) not in near, len(item[1]), item[0]),
    )
    room = min(RELATED_CONTEXT_MAX_CHARS, _MAX_TOTAL_BYTES - total)
    for path, content in others:
        if len(content) <= room:
            changed[path] = content
            room -= len(content)
    return changed


def read_workspace_files(workspace, include_tests=False):
    """
    Walk *workspace* and return a dict of {relative_path: content}.

    Binary and unreadable files are silently skipped.
    Files larger than _MAX_FILE_BYTES are truncated to avoid token overflows.
    Total content is capped at _MAX_TOTAL_BYTES (~100K tokens) as a safety net.
    """
    files = {}
    total_bytes = 0
    if not os.path.isdir(workspace):
        return files

    for root, dirs, filenames in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for fname in filenames:
            if not include_tests:
                if fname.startswith(_TEST_PREFIXES) or fname.endswith(_TEST_SUFFIXES):
                    continue
            fpath = os.path.join(root, fname)
            # "/" on every OS: these are matched against paths from git.
            rel_path = os.path.relpath(fpath, workspace).replace(os.sep, "/")
            try:
                with open(fpath, "r", errors="replace") as f:
                    content = f.read(_MAX_FILE_BYTES)
                remaining = _MAX_TOTAL_BYTES - total_bytes
                if remaining <= 0:
                    break
                if len(content) > remaining:
                    content = content[:remaining] + "\n... [truncated: workspace total size limit reached]"
                files[rel_path] = content
                total_bytes += len(content)
            except Exception:
                pass
        else:
            continue
        break  # propagate inner break when budget is exhausted
    return files
