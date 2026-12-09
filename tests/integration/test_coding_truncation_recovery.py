"""Integration tests for the coding-stage resilience fix.

Covers the two structural bugs the fix targets:

* **Bug A** — a truncated final JSON from the coding agent no longer fails
  the pipeline when the workspace shows real work. The outcome resolver
  produces a successful ``CodingResult`` with a warning.
* **Bug B** — an ``LlmCircuitOpen`` raised by the coding agent aborts the
  task immediately instead of burning the retry budget.

These tests drive the real ``PipelineExecutor`` end-to-end with stub
agents and a real SQLite DB, mirroring ``test_research_pipeline.py``.
"""
from __future__ import annotations

import json
import os

import pytest

from utils.result_types import CodingResult
from tests.integration.conftest import make_task, stub_agent, wired_executor


def _patch_outputs(monkeypatch, outputs_dir: str) -> None:
    import orchestrator.pipeline_executor as pe
    monkeypatch.setattr(pe, "OUTPUTS_DIR", outputs_dir)


def _patch_workspace(monkeypatch, ws_dir: str) -> None:
    import orchestrator.pipeline_executor as pe
    import utils.workspace as uw
    monkeypatch.setattr(pe, "WORKSPACE_DIR", ws_dir)
    monkeypatch.setattr(uw, "WORKSPACE_DIR", ws_dir)


class _TruncationSalvagedAgent:
    """Stub that returns the same CodingResult the real outcome resolver
    would produce when the final JSON was truncated but the workspace
    showed real work. Exercises the executor — no LLM, no SDK calls.
    """

    def run(self, *args, **kwargs):
        return CodingResult(
            success=True,
            summary="2 workspace file(s) added/modified",
            completed_steps=[],
            error="",
            warnings=[
                "Final assistant JSON was truncated; recovered success "
                "flag matches workspace state."
            ],
        )


class _CircuitOpenAgent:
    """Stub that raises LlmCircuitOpen — the classifier must abort the
    task immediately without consuming retries.
    """

    def __init__(self):
        self.call_count = 0

    def run(self, *args, **kwargs):
        from utils.llm_client import LlmCircuitOpen
        self.call_count += 1
        raise LlmCircuitOpen("simulated circuit open")


class _EmptyResponseRepeatAgent:
    """Stub that raises LlmEmptyResponseError twice — the classifier
    must allow one retry then abort (RETRY_ONCE_THEN_ABORT).
    """

    def __init__(self):
        self.call_count = 0

    def run(self, *args, **kwargs):
        from utils.llm_client import LlmEmptyResponseError
        self.call_count += 1
        raise LlmEmptyResponseError("stream ended (synthetic)")


class TestTruncationSalvageEndToEnd:
    def test_truncated_run_completes(self, db, tmp_path, monkeypatch):
        _patch_outputs(monkeypatch, str(tmp_path / "outputs"))
        _patch_workspace(monkeypatch, str(tmp_path / "workspace"))

        make_task(db, task_id="c-trunc", description="Build a thing")

        executor = wired_executor(
            "plan_and_build", db, {"coding": _TruncationSalvagedAgent()},
        )
        executor.execute("c-trunc")

        task = db.get_task("c-trunc")
        assert task["status"] == "completed"

        out_path = tmp_path / "outputs" / "c-trunc.json"
        assert out_path.exists()
        result = json.loads(out_path.read_text())
        assert result["status"] == "completed"
        coding = result["result"]
        assert coding["success"] is True
        # Truncation warning surfaces either inside the result or in the
        # pipeline_warnings rollup (depends on whether the executor lifted it).
        all_warnings = (coding.get("warnings") or []) + (result.get("pipeline_warnings") or [])
        assert any("truncated" in w.lower() for w in all_warnings)


class TestCircuitOpenAbortsImmediately:
    def test_circuit_open_no_retry(self, db, tmp_path, monkeypatch):
        _patch_outputs(monkeypatch, str(tmp_path / "outputs"))
        _patch_workspace(monkeypatch, str(tmp_path / "workspace"))

        make_task(db, task_id="c-circuit", description="Build a thing")

        agent = _CircuitOpenAgent()
        executor = wired_executor("plan_and_build", db, {"coding": agent})
        executor.execute("c-circuit")

        # ABORT path → exactly one agent call, no retries consumed.
        assert agent.call_count == 1
        task = db.get_task("c-circuit")
        assert task["status"] == "failed"
        assert task["retry_count"] == 0
        assert "LlmCircuitOpen" in (task.get("last_error") or "")


class TestEmptyResponseRetryOnceThenAbort:
    def test_empty_response_retries_once_then_aborts(self, db, tmp_path, monkeypatch):
        _patch_outputs(monkeypatch, str(tmp_path / "outputs"))
        _patch_workspace(monkeypatch, str(tmp_path / "workspace"))

        make_task(db, task_id="c-empty", description="Build a thing")

        agent = _EmptyResponseRepeatAgent()
        executor = wired_executor("plan_and_build", db, {"coding": agent})
        executor.execute("c-empty")

        # First call raises, classifier allows one retry; second call
        # raises again, classifier aborts. Total = 2 attempts, not 4.
        assert agent.call_count == 2
        task = db.get_task("c-empty")
        assert task["status"] == "failed"
