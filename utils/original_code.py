"""Run a command on the code as it was before the task changed it.

Answers "did this test already fail?". The run happens in a throwaway copy of the
workspace reset to the task's starting commit. Files git ignores (node_modules,
.venv, .env) come along, and installed packages are shared, so the only difference
is the task's own changes. The workspace itself is never touched.
"""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager

from utils import sandbox

logger = logging.getLogger(__name__)

TOOL_NAME = "run_on_original_code"
TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "Run a command on a temporary copy of the code as it was BEFORE this task, with "
            "the same installed packages. Use it when an existing test or build fails, to see "
            "whether it already failed before the task: run exactly the failing tests, in one "
            "command, with output that names each failing test. An error about a missing module "
            "or tool proves nothing about the tests. The workspace is not changed, and "
            "changes the command makes are thrown away."
        ),
        "parameters": {
            "type": "object",
            "properties": {"command": {
                "type": "string", "description": "Shell command, run from the root of the copy."}},
            "required": ["command"],
        },
    },
}


class OriginalCodeError(RuntimeError):
    """The copy could not be made."""


def _git(args: list[str], cwd: str, workspace: str) -> subprocess.CompletedProcess:
    from config import QA_COMMAND_TIMEOUT
    from utils.safe_env import trusted_git_env
    return sandbox.run(["git", *args], cwd=cwd, workspace=workspace, trusted=True,
                       timeout=QA_COMMAND_TIMEOUT, env=trusted_git_env())


def available(workspace: str, commit: str | None) -> bool:
    """Whether the task started from existing code in a repository of its own."""
    if not commit or not os.path.isdir(os.path.join(workspace, ".git")):
        return False
    try:
        r = _git(["ls-tree", "-r", "--name-only", commit], workspace, workspace)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and bool(set(r.stdout.split("\n")) - {"", ".gitignore"})


def _copy(source: str, dest: str) -> None:
    """Copy a folder, links as links. Uses the disk's copy-on-write when it has it."""
    fast = {"darwin": ["cp", "-cRp"], "linux": ["cp", "-a", "--reflink=auto"]}.get(sys.platform)
    if fast:
        r = subprocess.run([*fast, source, dest], capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            return
        logger.info(f"fast copy failed, copying file by file: {r.stderr.strip()[:200]}")
        shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(source, dest, symlinks=True)


def _installed_from(workspace: str) -> bool:
    """Whether a package was installed as a link to the workspace (pip install -e).
    Importing it would then load the changed code, also from the copy."""
    roots = [os.path.join(sandbox.state_dir(workspace), "pyuser"),
             os.path.join(workspace, ".venv"), os.path.join(workspace, "venv")]
    for root in roots:
        for pattern in ("*.pth", "__editable__*"):
            for name in glob.glob(os.path.join(glob.escape(root), "**", "site-packages", pattern),
                                  recursive=True):
                try:
                    with open(name, encoding="utf-8", errors="replace") as f:
                        if workspace in f.read():
                            return True
                except OSError:
                    continue
    return False


def run(command: str, workspace: str, commit: str, timeout: float) -> subprocess.CompletedProcess:
    """Run *command* on the workspace as it was at *commit*. Raises OriginalCodeError,
    or TimeoutExpired like ``sandbox.run``."""
    workspace = os.path.realpath(workspace)
    with copy_of(workspace, commit) as (copy, env):
        # A command that names the workspace by its full path would test the new code.
        command = re.sub(rf"{re.escape(workspace)}(?![\w.-])", lambda _: copy, command)
        return sandbox.run(command, cwd=copy, workspace=workspace, timeout=timeout, env=env)


@contextmanager
def copy_of(workspace: str, commit: str | None = None):
    """A throwaway copy of the workspace, as it is or as it was at *commit*: its path and
    the environment for commands in it. Raises OriginalCodeError."""
    from utils.safe_env import scrubbed_env
    from utils.workspace import remove_tree
    workspace = os.path.realpath(workspace)
    # In the workspace's own install folder: its sandbox may already write there.
    parent = tempfile.mkdtemp(prefix="original-", dir=sandbox.state_dir(workspace))
    copy = os.path.join(parent, os.path.basename(workspace))
    try:
        try:
            _copy(workspace, copy)
            for args in (["reset", "--hard", "--quiet", commit], ["clean", "-fdq"]) if commit else ():
                r = _git(args, copy, workspace)
                if r.returncode != 0:
                    raise OriginalCodeError(f"git {args[0]} failed: {r.stderr.strip()[-300:]}")
        except (OSError, shutil.Error, subprocess.TimeoutExpired) as e:
            raise OriginalCodeError(f"could not copy the workspace: {e}") from e
        env = scrubbed_env()
        if _installed_from(workspace):
            paths = [os.path.join(copy, "src"), copy, env.get("PYTHONPATH", "")]
            env["PYTHONPATH"] = os.pathsep.join(p for p in paths if p)
        yield copy, env
    finally:
        try:
            remove_tree(parent)
        except OSError as e:
            logger.warning(f"could not delete {parent}: {e}")


_FAILED = re.compile(r"\bFAIL(?:ED|URE)?\b|\bERROR\b|^\s*not ok\b|[✕✗✖●×]")
_NOT_A_RESULT = re.compile(r"not found|no tests ran|_FailedTest", re.I)


def names_failure(output: str, test: str) -> bool:
    """Whether a test runner's *output* reports *test* as failed.

    With a file (``tests/test_a.py::test_x``) the whole id has to match: another file
    may have a test of the same name.
    """
    test = test.strip()
    if len(test) < 4:
        return False
    wanted = re.compile(rf"(?<![\w/]){re.escape(test)}(?!\w)")
    return any(wanted.search(line) and _FAILED.search(line) and not _NOT_A_RESULT.search(line)
               for line in output.splitlines())
