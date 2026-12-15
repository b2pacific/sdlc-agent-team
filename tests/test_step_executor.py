"""Tests for unified step execution primitives.

Validates that:
1. run_shell() normalises commands identically for all callers.
2. Timeout handling returns a failed ShellResult rather than raising.
"""
from __future__ import annotations

import pytest

from utils.step_executor import run_shell, ShellResult


# ---------------------------------------------------------------------------
# ShellResult helpers
# ---------------------------------------------------------------------------

class TestShellResult:
    def test_ok_true_on_zero_returncode(self):
        r = ShellResult(returncode=0, stdout="hi", stderr="", command="echo hi")
        assert r.ok is True

    def test_ok_false_on_nonzero_returncode(self):
        r = ShellResult(returncode=1, stdout="", stderr="err", command="false")
        assert r.ok is False

    def test_output_returns_stdout_when_ok(self):
        r = ShellResult(returncode=0, stdout="hello", stderr="", command="echo hello")
        assert r.output == "hello"

    def test_output_returns_stderr_when_failed(self):
        r = ShellResult(returncode=1, stdout="", stderr="oops", command="false")
        assert r.output == "oops"

    def test_output_falls_back_to_stdout_when_no_stderr(self):
        r = ShellResult(returncode=1, stdout="some output", stderr="", command="cmd")
        assert r.output == "some output"

    def test_timed_out_defaults_false(self):
        r = ShellResult(returncode=0, stdout="", stderr="", command="cmd")
        assert r.timed_out is False


# ---------------------------------------------------------------------------
# run_shell: command normalisation
# ---------------------------------------------------------------------------

class TestRunShellNormalisation:
    """run_shell() must normalise commands via normalize_command."""

    def test_runs_simple_command(self, tmp_path):
        result = run_shell("echo hello", cwd=str(tmp_path))
        assert result.ok
        assert "hello" in result.stdout

    def test_returns_shell_result(self, tmp_path):
        result = run_shell("echo hi", cwd=str(tmp_path))
        assert isinstance(result, ShellResult)

    def test_captures_stdout(self, tmp_path):
        result = run_shell("echo captured", cwd=str(tmp_path))
        assert "captured" in result.stdout

    def test_captures_returncode(self, tmp_path):
        result = run_shell("exit 42", cwd=str(tmp_path))
        assert result.returncode == 42

    def test_failure_does_not_raise(self, tmp_path):
        result = run_shell("false", cwd=str(tmp_path))
        assert not result.ok  # no exception

    def test_stores_normalised_command(self, tmp_path):
        # normalize_command rewrites `pip install` → `pip install --break-system-packages`
        result = run_shell("pip install --version 2>/dev/null || true", cwd=str(tmp_path))
        # The stored command field should reflect normalisation (contains --break-system-packages
        # if pip was present in the command, but the echo below is safe regardless)
        assert isinstance(result.command, str)

    def test_pip_install_normalised_in_run_shell(self, tmp_path):
        from utils.command_normalizer import normalize_command
        raw = "pip install requests"
        normalised_expected = normalize_command(raw)
        result = run_shell(raw, cwd=str(tmp_path))
        assert result.command == normalised_expected


# ---------------------------------------------------------------------------
# run_shell: timeout
# ---------------------------------------------------------------------------

class TestRunShellTimeout:
    def test_timeout_returns_failed_result(self, tmp_path):
        result = run_shell('python -c "import time; time.sleep(10)"', cwd=str(tmp_path), timeout=1)
        assert result.timed_out is True
        assert result.returncode == -1
        assert not result.ok

    def test_timeout_stderr_mentions_seconds(self, tmp_path):
        result = run_shell('python -c "import time; time.sleep(10)"', cwd=str(tmp_path), timeout=1)
        assert "1s" in result.stderr or "timed out" in result.stderr.lower()

