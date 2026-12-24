"""The verifier's short answer is expanded into full criteria and test files."""
from __future__ import annotations

import json

import agents.verifier.agent as agent_mod
import agents.verifier.llm as llm
from agents.verifier.agent import VerifierAgent

CRITERIA = ["adds", "never negative", "is fast"]


def _verify(monkeypatch, tmp_path, answer):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    seen = {}

    def fake(messages, **_k):
        seen["user"] = messages[1]["content"]
        return json.dumps(answer)
    monkeypatch.setattr(llm, "call_llm", fake)
    monkeypatch.setattr(agent_mod, "recheck_tests", lambda *a, **k: {})
    result = VerifierAgent().run({"task_id": "t", "description": "d", "workspace_path": str(tmp_path)},
                                 acceptance_criteria=CRITERIA)
    return result, seen["user"], sorted(p.name for p in tmp_path.glob("verify*"))


def test_each_oracle_runs_alone_with_the_shared_part(monkeypatch, tmp_path):
    res, sent, left = _verify(monkeypatch, tmp_path, {
        "criteria": [{"id": 1, "status": "satisfied"}, {"id": 2, "status": "satisfied"},
                     {"id": 3, "status": "partial"}],
        "common": "from calc import add",
        "oracles": [{"id": 1, "content": "assert add(1, 2) == 3"},
                    {"id": "2", "content": "assert add(-1, 0) >= 0, add(-1, 0)"},
                    {"id": 3, "skip_reason": "timing"}]})
    assert [o["passed"] for o in res.oracles] == [True, False, None]
    assert res.oracles[2]["skip_reason"] == "timing"
    assert res.verdict == "unmet" and res.unmet_criteria == ["never negative"]
    assert left == [] and '"1": "adds"' in sent


def test_unknown_ids_are_ignored_and_missing_ones_reported(monkeypatch, tmp_path):
    res, _, _ = _verify(monkeypatch, tmp_path, {
        "criteria": [{"id": 1, "status": "satisfied"}, {"id": 0, "status": "unmet"},
                     {"id": 9, "status": "unmet"}, {"status": "unmet"}, "junk"],
        "oracles": [{"id": 9, "content": "assert False"}]})
    assert {c["criterion"]: c["status"] for c in res.criteria} == {
        "adds": "satisfied", "never negative": "partial", "is fast": "partial"}
    assert res.verdict == "verified" and res.oracles == []


def test_other_languages_keep_their_own_path_and_command():
    got = llm._expand({"common": "// c", "oracles": [
        {"id": 1, "path": "a_test.go", "content": "x", "run_command": "go test a_test.go"},
        {"id": 2, "path": "b.js", "content": "y"}]}, CRITERIA)["oracles"]
    assert got[0]["run_command"] == "go test a_test.go" and got[0]["content"] == "x\n"
    assert got[1]["run_command"] == ""      # reported as not run, never guessed


def test_requirements_are_derived_and_checked_in_one_call(monkeypatch):
    """No spec stage: ids continue after the given criteria, blanks keep their place."""
    calls = []

    def fake(messages, **_k):
        calls.append(messages[0]["content"])
        return json.dumps({
            "requirements": ["adds", "", "rounds"],
            "criteria": [{"id": 1, "status": "satisfied"}, {"id": 2, "status": "satisfied"},
                         {"id": 4, "status": "unmet"}],
            "oracles": [{"id": 4, "content": "assert True"}]})
    monkeypatch.setattr(llm, "call_llm", fake)
    got = llm.verify({"description": "d"}, ["Edge case: empty"], {}, [], {}, derive=True)
    assert [(c["criterion"], c["status"]) for c in got["criteria"]] == [
        ("Edge case: empty", "satisfied"), ("adds", "satisfied"), ("rounds", "unmet")]
    assert got["oracles"][0]["criterion"] == "rounds"
    assert len(calls) == 1 and "number them from 2" in calls[0]
