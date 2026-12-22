"""QA's short report, and the notes that stop throwaway environments."""
from __future__ import annotations

import json

import pytest

import agents.qa.agent as qa_agent
from agents.qa.agent import QAAgent, format_qa_feedback, full_results
from agents.qa.llm import _build_qa_context
from utils import sandbox
from utils.workspace_tools import WorkspaceToolRunner

CASES = [{"case_id": f"TC-{i}", "scenario": f"s{i}"} for i in (1, 2, 3)]


def _run(monkeypatch, tmp_path, report):
    monkeypatch.setattr(qa_agent, "run_qa_loop", lambda *a, **k: report)
    monkeypatch.setattr(qa_agent, "commit_changes", lambda *a, **k: None)
    return QAAgent().run({"task_id": "t", "workspace_path": str(tmp_path)}, [], test_cases=CASES)


def test_short_report_is_filled_in(monkeypatch, tmp_path):
    res = _run(monkeypatch, tmp_path, {
        "overall_status": "failed", "summary": "2 passed, 1 failed", "command": "pytest -q",
        "passed": ["TC-1", "TC-2"], "coverage_gaps": ["timeouts"],
        "results": [{"test_id": "TC-3", "name": "test_c", "status": "failed", "error": "1 != 2"}]})
    assert {r["test_id"]: r["status"] for r in res.results} == {
        "TC-1": "passed", "TC-2": "passed", "TC-3": "failed"}
    assert all(r["command"] == "pytest -q" for r in res.results)
    assert res.overall_status == "failed" and res.coverage == {"gaps": ["timeouts"]}
    feedback = format_qa_feedback(res)
    assert "TC-3 test_c" in feedback and "1 != 2" in feedback and "TC-1" not in feedback


def test_unreported_case_is_not_counted_as_passed():
    got = full_results({"overall_status": "passed", "passed": ["TC-1", "TC-2"]}, CASES)
    assert (got[-1]["test_id"], got[-1]["status"]) == ("TC-3", "skipped")


def test_failure_wins_over_a_passed_id():
    got = full_results({"passed": ["TC-1", "TC-2", "TC-3"],
                        "results": [{"test_id": "TC-1", "status": "failed"}]}, CASES)
    assert [r["status"] for r in got if r["test_id"] == "TC-1"] == ["failed"]


def test_setup_failure_lists_nothing():
    assert full_results({"overall_status": "setup_failed", "results": []}, CASES) == []


def test_empty_case_fields_are_not_sent(tmp_path):
    case = {"case_id": "TC-1", "scenario": "x", "preconditions": "None", "inputs": 0,
            "mock_requirements": "none", "mock_fields_to_preserve": []}
    text = _build_qa_context({}, [case], {}, str(tmp_path))
    assert json.dumps({"case_id": "TC-1", "scenario": "x", "inputs": 0}) in text


@pytest.mark.parametrize("active", [True, False])
def test_install_note_only_when_installs_are_private(monkeypatch, tmp_path, active):
    monkeypatch.setattr(sandbox, "status", lambda: sandbox.SandboxStatus("x", active, False))
    texts = {d["function"]["name"]: d["function"]["description"]
             for d in WorkspaceToolRunner(str(tmp_path)).definitions}
    assert "Leave temporary files" in texts["run_command"]
    assert ("don't create a virtual environment" in texts["run_command"]) is active
    assert "Leave temporary files" not in texts["run_workspace_command"]


def test_qa_loop_uses_its_own_model(monkeypatch, tmp_path):
    """It used the coding agent's model, which ignored QA's tier and overrides."""
    import agents.qa.llm as qa_llm
    seen = {}
    monkeypatch.setattr(qa_llm, "model_for", lambda agent: f"model-for-{agent}")
    monkeypatch.setattr(qa_llm, "run_with_tools", lambda *a, **k: seen.update(k) or "{}")
    qa_llm.run_qa_loop({}, CASES, {}, str(tmp_path), WorkspaceToolRunner(str(tmp_path)))
    assert seen["model"] == "model-for-qa"
