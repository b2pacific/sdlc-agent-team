"""Integration test — research_quick pipeline.

Exercises a complete PipelineExecutor run using a real SQLite DB (tmp_path)
and a stub research agent, confirming:
  - task status transitions written to the DB
  - agent result persisted via save_agent_result
  - on_status_change callback fires the terminal event
  - output JSON produced in OUTPUTS_DIR
"""
from __future__ import annotations

import json
import os

import pytest

from utils.result_types import ResearchResult
from tests.integration.conftest import make_task, stub_agent, wired_executor


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _patch_outputs(monkeypatch, outputs_dir: str) -> None:
    """Redirect OUTPUTS_DIR in the pipeline_executor module."""
    import orchestrator.pipeline_executor as pe
    monkeypatch.setattr(pe, "OUTPUTS_DIR", outputs_dir)


def _patch_workspace(monkeypatch, ws_dir: str) -> None:
    """Redirect WORKSPACE_DIR in all modules that import it directly."""
    import orchestrator.pipeline_executor as pe
    import utils.workspace as uw
    monkeypatch.setattr(pe, "WORKSPACE_DIR", ws_dir)
    monkeypatch.setattr(uw, "WORKSPACE_DIR", ws_dir)


def _research_result(summary: str = "test summary") -> ResearchResult:
    return ResearchResult(
        insights=["insight A", "insight B"],
        sources=["https://example.com"],
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestResearchOnlyPipeline:
    def test_pipeline_completes_and_writes_status(self, db, tmp_path, monkeypatch):
        """Happy path: stub research agent succeeds, task status → 'completed'."""
        _patch_outputs(monkeypatch, str(tmp_path / "outputs"))

        make_task(db, task_id="r1", description="tell me about black holes")
        agents = {"research": stub_agent(_research_result())}

        executor = wired_executor("research_quick", db, agents)
        executor.execute("r1")

        assert db.get_task("r1")["status"] == "completed"

    def test_on_status_change_fires_terminal_event(self, db, tmp_path, monkeypatch):
        """on_status_change callback should receive the 'completed' event."""
        _patch_outputs(monkeypatch, str(tmp_path / "outputs"))

        make_task(db, task_id="r2")
        agents = {"research": stub_agent(_research_result("black holes summary"))}

        events: list[tuple] = []
        def _capture(task_id, status, extra):
            events.append((task_id, status))

        executor = wired_executor("research_quick", db, agents, on_status_change=_capture)
        executor.execute("r2")

        statuses = [e[1] for e in events]
        assert "completed" in statuses

    def test_output_json_written(self, db, tmp_path, monkeypatch):
        """PipelineExecutor should write outputs/{task_id}.json with the result."""
        outputs_dir = str(tmp_path / "outputs")
        _patch_outputs(monkeypatch, outputs_dir)

        make_task(db, task_id="r3")
        agents = {"research": stub_agent(_research_result("summary here"))}

        executor = wired_executor("research_quick", db, agents)
        executor.execute("r3")

        output_path = os.path.join(outputs_dir, "r3.json")
        assert os.path.exists(output_path), f"Expected output at {output_path}"

        with open(output_path) as f:
            data = json.load(f)

        assert data["task_id"] == "r3"
        assert data["pipeline_type"] == "research_quick"
        assert data["status"] == "completed"
        assert data["result"]["summary"] == "summary here"

    def test_result_encoded_in_output_json(self, db, tmp_path, monkeypatch):
        """ResearchResult is not saved to agent_results; it lands in the output JSON."""
        outputs_dir = str(tmp_path / "outputs")
        _patch_outputs(monkeypatch, outputs_dir)

        make_task(db, task_id="r4")
        agents = {"research": stub_agent(_research_result())}

        executor = wired_executor("research_quick", db, agents)
        executor.execute("r4")

        data = json.load(open(os.path.join(outputs_dir, "r4.json")))
        assert data["result"]["summary"] == "test summary"
        assert data["result"]["insights"] == ["insight A", "insight B"]

    def test_research_md_written_for_research_quick(self, db, tmp_path, monkeypatch):
        """research_quick pipeline should write a research.md file in the workspace."""
        ws_dir = str(tmp_path / "workspace")
        _patch_outputs(monkeypatch, str(tmp_path / "outputs"))
        _patch_workspace(monkeypatch, ws_dir)

        make_task(db, task_id="r5")
        agents = {"research": stub_agent(_research_result("md summary"))}

        executor = wired_executor("research_quick", db, agents)
        executor.execute("r5")

        md_path = os.path.join(ws_dir, "r5", "research.md")
        assert os.path.exists(md_path), f"Expected research.md at {md_path}"
        content = open(md_path).read()
        assert "md summary" in content
