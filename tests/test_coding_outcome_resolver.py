"""Tests for agents.coding.llm._resolve_coding_outcome.

Covers the full decision table from the plan:
  1. clean parse + success=true + state shows work     → success
  2. clean parse + success=false                       → trust model
  3. clean parse + success=true + no work observed     → flip to failed
  4. partial parse + success=true recovered + work     → salvage_partial_truncated
  5. partial parse + no success + work                 → infer_success_from_state
  6. partial parse + no work                           → incomplete_and_empty
  7. LlmEmptyResponseError + work                      → salvage_empty_response
  8. LlmEmptyResponseError + no work                   → re-raise
  9. infra exception (any state)                       → re-raise
"""
from __future__ import annotations

import pytest

from agents.coding.llm import _resolve_coding_outcome, _extract_extra_paths
from utils.llm_client import (
    LlmCircuitOpen,
    LlmEmptyResponseError,
    LlmFirstMessageTimeoutError,
    LlmIdleTimeoutError,
    LlmRateLimitError,
    LlmTimeoutError,
)
from utils.workspace_state import WorkspaceState


_WORK = WorkspaceState(files_present=2, files_added_or_modified=2)
_NO_WORK = WorkspaceState()
_EXT_WORK = WorkspaceState(extra_paths_touched=["/Users/x/out.md"])


CLEAN_OK = '{"success": true, "summary": "ok", "completed_steps": ["a", "b"]}'
CLEAN_FAIL = '{"success": false, "summary": "blocked", "error": "x"}'
PARTIAL_OK = '{"success": true, "summary": "half written'
PARTIAL_UNKNOWN = '{"comple'


class TestCleanParse:
    def test_clean_success_with_work(self):
        out = _resolve_coding_outcome(CLEAN_OK, _WORK, None)
        assert out["success"] is True
        assert out["summary"] == "ok"
        assert out["completed_steps"] == ["a", "b"]
        assert out["_resolution"] == "clean_success"

    def test_clean_failure_trusts_model(self):
        out = _resolve_coding_outcome(CLEAN_FAIL, _WORK, None)
        assert out["success"] is False
        assert out["error"] == "x"
        assert out["_resolution"] == "clean_failure"

    def test_clean_success_but_no_work_flips_to_failed(self):
        out = _resolve_coding_outcome(CLEAN_OK, _NO_WORK, None)
        assert out["success"] is False
        assert "no files were written" in out["error"]
        assert out["_resolution"] == "phantom_success_rejected"

    def test_clean_success_no_workspace_but_extra_paths_passes(self):
        out = _resolve_coding_outcome(CLEAN_OK, _EXT_WORK, None)
        assert out["success"] is True
        assert out["_resolution"] == "clean_success"


class TestPartialParse:
    def test_partial_with_recovered_success_and_work(self):
        out = _resolve_coding_outcome(PARTIAL_OK, _WORK, None)
        assert out["success"] is True
        assert out["_resolution"] == "salvage_partial_truncated"
        assert any("truncated" in w.lower() for w in out["warnings"])

    def test_partial_no_success_recovered_but_work_present(self):
        out = _resolve_coding_outcome(PARTIAL_UNKNOWN, _WORK, None)
        assert out["success"] is True
        assert out["_resolution"] == "infer_success_from_state"
        assert any("inferred" in w.lower() for w in out["warnings"])

    def test_partial_and_no_work_is_failure(self):
        out = _resolve_coding_outcome(PARTIAL_UNKNOWN, _NO_WORK, None)
        assert out["success"] is False
        assert out["_resolution"] == "incomplete_and_empty"


class TestEmptyResponseException:
    def test_empty_response_with_work_is_salvaged(self):
        exc = LlmEmptyResponseError("stream ended")
        out = _resolve_coding_outcome(None, _WORK, exc)
        assert out["success"] is True
        assert out["_resolution"] == "salvage_empty_response"

    def test_empty_response_no_work_reraises(self):
        exc = LlmEmptyResponseError("stream ended")
        with pytest.raises(LlmEmptyResponseError):
            _resolve_coding_outcome(None, _NO_WORK, exc)


class TestInfraExceptionsAlwaysReraise:
    @pytest.mark.parametrize("exc_cls,msg", [
        (LlmCircuitOpen, "circuit open"),
        (LlmRateLimitError, "rate limit"),
        (LlmIdleTimeoutError, "no SDK message for Ns"),
        (LlmTimeoutError, "hard timeout"),
        (LlmFirstMessageTimeoutError, "no first message"),
    ])
    def test_reraises_with_any_state(self, exc_cls, msg):
        with pytest.raises(exc_cls):
            _resolve_coding_outcome(None, _WORK, exc_cls(msg))
        with pytest.raises(exc_cls):
            _resolve_coding_outcome(None, _NO_WORK, exc_cls(msg))


class TestExtractExtraPaths:
    def test_shell_redirect_detected(self):
        log = [
            {"name": "run_command", "args_snippet": "echo hi > /tmp/x.md", "returncode": 0},
        ]
        assert _extract_extra_paths(log) == ["/tmp/x.md"]

    def test_failed_redirect_not_counted(self):
        log = [
            {"name": "run_command", "args_snippet": "echo > /tmp/y.md", "returncode": 1},
        ]
        assert _extract_extra_paths(log) == []

    def test_workspace_command_ignored(self):
        # Read-only run_workspace_command shouldn't count as a write.
        log = [
            {"name": "run_workspace_command", "args_snippet": "cat > /tmp/z.md", "returncode": 0},
        ]
        assert _extract_extra_paths(log) == []

    def test_tee_and_cp_detected(self):
        log = [
            {"name": "run_command", "args_snippet": "echo data | tee /etc/conf", "returncode": 0},
            {"name": "run_command", "args_snippet": "cp src.md /Users/me/dest.md", "returncode": 0},
        ]
        paths = _extract_extra_paths(log)
        assert "/etc/conf" in paths
        assert "/Users/me/dest.md" in paths

    def test_dedup_preserves_order(self):
        log = [
            {"name": "run_command", "args_snippet": "echo a > /tmp/a", "returncode": 0},
            {"name": "run_command", "args_snippet": "echo b > /tmp/a", "returncode": 0},
            {"name": "run_command", "args_snippet": "echo c > /tmp/b", "returncode": 0},
        ]
        assert _extract_extra_paths(log) == ["/tmp/a", "/tmp/b"]
