"""Shared shell execution primitive for builder and QA agents.

Centralises command normalisation, subprocess invocation, and timeout
handling so both agents get identical semantics without code duplication.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from typing import Optional

from config import QA_COMMAND_TIMEOUT
from utils.command_normalizer import normalize_command


@dataclass
class ShellResult:
    """Structured result from a single shell invocation."""
    returncode: int
    stdout: str
    stderr: str
    command: str   # normalised command that was actually executed
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        """Combined output; prefers stderr for non-zero exits."""
        return (self.stderr or self.stdout) if not self.ok else self.stdout


def run_shell(
    command: str,
    cwd: str,
    timeout: int = QA_COMMAND_TIMEOUT,
    env: Optional[dict] = None,
) -> ShellResult:
    """Canonical shell runner.

    - Normalises *command* via ``normalize_command`` before execution.
    - Captures stdout/stderr; never raises — callers decide error semantics.
    - Returns a timed-out ``ShellResult`` (returncode=-1) on timeout rather
      than letting ``subprocess.TimeoutExpired`` propagate.

    Args:
        command: Raw command string (will be normalised).
        cwd:     Working directory for the subprocess.
        timeout: Wall-clock seconds before the process is killed.
        env:     Optional environment dict; a secret-scrubbed copy of the
                 parent env when None.

    The command is first checked by ``utils.command_policy`` (callers run
    LLM-written tests/oracles here). A refusal returns a failed ``ShellResult``
    (returncode 126) without running anything.
    """
    normalized = normalize_command(command)
    from utils.command_policy import check_command
    from utils.stage_context import get_stage
    stage = get_stage()
    decision = check_command(
        normalized, cwd,
        task_id=stage.task_id if stage else "",
        agent=stage.agent if stage else "",
        db=stage.db if stage else None,
    )
    if not decision.allowed:
        return ShellResult(returncode=126, stdout="",
                           stderr=decision.as_error()["error"], command=normalized)
    if env is None:
        # Never hand LLM-written commands secrets.
        from utils.safe_env import scrubbed_env
        env = scrubbed_env()
    try:
        result = subprocess.run(
            normalized,
            shell=True,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=timeout,
            env=env,
        )
        return ShellResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            command=normalized,
        )
    except subprocess.TimeoutExpired:
        return ShellResult(
            returncode=-1,
            stdout="",
            stderr=f"Command timed out after {timeout}s: {normalized}",
            command=normalized,
            timed_out=True,
        )
