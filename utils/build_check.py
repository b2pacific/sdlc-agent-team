"""Lightweight compile-only gate for the CodingAgent's post-loop safety net.

Detects the build manifest at the workspace root and runs the lightest
compile-only check (NOT full tests — that is QA's job).
Returns (passed: bool, output: str). Never raises.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from typing import Optional

from config import QA_COMMAND_TIMEOUT

logger = logging.getLogger(__name__)
_COMPILE_TIMEOUT = QA_COMMAND_TIMEOUT


def _run(cmd: str, cwd: str, env=None) -> tuple[int, str]:
    try:
        from utils import sandbox
        r = sandbox.run(cmd, cwd=cwd, timeout=_COMPILE_TIMEOUT, env=env)
        return r.returncode, (r.stderr + r.stdout).strip()
    except subprocess.TimeoutExpired:
        return -1, f"Compile check timed out after {_COMPILE_TIMEOUT}s"
    except Exception as exc:
        return -1, f"Compile check error: {exc}"


def _changed_py_files(workspace: str, original_commit: Optional[str]) -> list[str]:
    """Return .py files changed since original_commit; falls back to all .py files."""
    if original_commit:
        try:
            from utils.safe_env import trusted_git_env
            r = subprocess.run(
                ["git", "diff", "--name-only", f"{original_commit}..HEAD"],
                cwd=workspace, capture_output=True, text=True, timeout=15,
                env=trusted_git_env(),
            )
            if r.returncode == 0:
                files = [
                    os.path.join(workspace, f.strip())
                    for f in r.stdout.splitlines()
                    if f.strip().endswith(".py")
                ]
                if files:
                    return [f for f in files if os.path.isfile(f)]
        except (subprocess.TimeoutExpired, OSError):
            pass

    # Fallback: walk workspace
    result = []
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [
            d for d in dirnames
            if d not in (".git", "__pycache__", "node_modules", ".venv", "venv")
            and not d.startswith(".")
        ]
        for name in filenames:
            if name.endswith(".py"):
                result.append(os.path.join(dirpath, name))
    return result


def _npm_script_exists(workspace: str, script: str) -> bool:
    pkg = os.path.join(workspace, "package.json")
    try:
        with open(pkg) as f:
            data = json.load(f)
        return script in (data.get("scripts") or {})
    except Exception:
        return False


def run_build_check(
    workspace: str,
    original_commit: Optional[str] = None,
) -> tuple[bool, str]:
    """Detect build manifest and run the appropriate compile-only check.

    Manifest priority:
      go.mod > Cargo.toml > pom.xml > build.gradle[.kts] > package.json
      > pyproject.toml / setup.py

    Returns (True, "") if compilation passed or no manifest was found.
    Returns (False, error_output) on compile failure.
    """
    # Builds run repository code (npm scripts, build.rs, cgo...). Give them a
    # credential-free environment.
    from utils.safe_env import scrubbed_env
    env = scrubbed_env()

    # Go
    if os.path.isfile(os.path.join(workspace, "go.mod")):
        rc, out = _run("go build ./...", workspace, env)
        if rc != 0:
            return False, f"go build ./... failed:\n{out}"
        rc, out = _run("go vet ./...", workspace, env)
        if rc != 0:
            return False, f"go vet ./... failed:\n{out}"
        return True, ""

    # Rust
    if os.path.isfile(os.path.join(workspace, "Cargo.toml")):
        rc, out = _run("cargo check", workspace, env)
        return (True, "") if rc == 0 else (False, f"cargo check failed:\n{out}")

    # Java — Maven
    if os.path.isfile(os.path.join(workspace, "pom.xml")):
        rc, out = _run("mvn compile -q", workspace, env)
        return (True, "") if rc == 0 else (False, f"mvn compile failed:\n{out}")

    # Java — Gradle (wrapper preferred; fall back to system gradle)
    for gradle_manifest in ("build.gradle", "build.gradle.kts"):
        if os.path.isfile(os.path.join(workspace, gradle_manifest)):
            has_wrapper = os.path.isfile(os.path.join(workspace, "gradlew"))
            gradle_cmd = "./gradlew" if has_wrapper else "gradle"
            rc, out = _run(f"{gradle_cmd} compileJava --quiet", workspace, env)
            return (
                (True, "") if rc == 0
                else (False, f"{gradle_cmd} compileJava failed:\n{out}")
            )

    # JS/TS — only if a build/typecheck script exists
    if os.path.isfile(os.path.join(workspace, "package.json")):
        for script in ("build", "typecheck"):
            if _npm_script_exists(workspace, script):
                rc, out = _run(f"npm run {script}", workspace, env)
                return (
                    (True, "") if rc == 0
                    else (False, f"npm run {script} failed:\n{out}")
                )
        return True, ""  # no build/typecheck script — skip

    # Python
    for manifest in ("pyproject.toml", "setup.py"):
        if os.path.isfile(os.path.join(workspace, manifest)):
            py_files = _changed_py_files(workspace, original_commit)
            if not py_files:
                return True, ""
            python = "python3" if sys.platform == "darwin" else "python"
            file_list = " ".join(f'"{p}"' for p in py_files)
            rc, out = _run(f"{python} -m py_compile {file_list}", workspace, env)
            return (True, "") if rc == 0 else (False, f"py_compile failed:\n{out}")

    return True, ""  # no recognized manifest
