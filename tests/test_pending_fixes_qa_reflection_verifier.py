"""QA fixes wrong tests instead of failing correct code; reflection runs again;
the verifier checks the spec's edge cases."""
from __future__ import annotations

import json

import pytest

from agents.qa.agent import settle_wrong_tests, QAAgent
from agents.qa.llm import _build_qa_context, QA_SYSTEM_PROMPT
from agents.reflection.agent import ReflectionAgent
from agents.verifier.agent import VerifierAgent
from orchestrator.agent_registry import _qa_inputs, _verifier_inputs, _spec_lists
from utils.result_types import SpecResult, ReflectionResult


# --------------------------------------------------------------------- QA

def _wrong(name="t1"):
    return {"test_id": name, "status": "failed", "failure_cause": "test",
            "spec_reference": "'empty input returns []'"}


class TestSettleWrongTests:
    def test_only_wrong_tests_failing_passes(self):
        results = [{"test_id": "ok", "status": "passed"}, _wrong()]
        status, summary = settle_wrong_tests("failed", "1 passed, 1 failed", results)
        assert status == "passed"
        assert results[1]["status"] == "skipped"
        assert "contradicts the spec" in results[1]["skip_reason"]
        assert "no implementation failures" in summary

    def test_real_failure_keeps_failed(self):
        results = [_wrong(), {"test_id": "t2", "status": "failed",
                              "failure_cause": "implementation"}]
        status, _ = settle_wrong_tests("failed", "s", results)
        assert status == "failed"
        assert results[0]["status"] == "failed"  # untouched

    def test_wrong_test_without_spec_quote_still_fails(self):
        r = _wrong()
        r["spec_reference"] = "  "
        status, _ = settle_wrong_tests("failed", "s", [r])
        assert status == "failed"

    def test_unlabelled_failure_counts_as_code(self):
        status, _ = settle_wrong_tests("failed", "s", [{"status": "error"}])
        assert status == "failed"

    @pytest.mark.parametrize("status", ["setup_failed", "passed"])
    def test_other_statuses_untouched(self, status):
        assert settle_wrong_tests(status, "s", [_wrong()])[0] == status

    def test_failed_with_no_results_stays_failed(self):
        assert settle_wrong_tests("failed", "s", [])[0] == "failed"


class TestQaGetsSpec:
    def test_context_lists_spec(self, tmp_path):
        ctx = _build_qa_context(
            {"description": "d"}, [], {}, str(tmp_path),
            spec={"acceptance_criteria": ["returns sum"],
                  "edge_cases": ["empty list returns 0"]},
        )
        assert "SPEC" in ctx
        assert "criterion: returns sum" in ctx
        assert "edge case: empty list returns 0" in ctx

    def test_no_spec_no_block(self, tmp_path):
        assert "SPEC" not in _build_qa_context({"description": "d"}, [], {}, str(tmp_path))

    def test_prompt_tells_qa_to_fix_wrong_expectations(self):
        assert "FIX the test's EXPECTATION" in QA_SYSTEM_PROMPT
        assert "failure_cause" in QA_SYSTEM_PROMPT

    def test_inputs_from_pm_output(self):
        pm = SpecResult(acceptance_criteria=["a"], edge_cases=["e"])
        inputs = _qa_inputs({"task_id": "t"}, {"pm": pm})
        assert inputs["spec"] == {"acceptance_criteria": ["a"], "edge_cases": ["e"]}

    def test_inputs_from_persisted_spec_string(self):
        task = {"task_id": "t",
                "spec_json": json.dumps({"acceptance_criteria": ["a"],
                                         "edge_cases": ["e"]})}
        assert _qa_inputs(task, {})["spec"]["edge_cases"] == ["e"]

    def test_no_spec_no_key(self):
        assert "spec" not in _qa_inputs({"task_id": "t"}, {})

    def test_agent_settles_wrong_test_end_to_end(self, tmp_path, monkeypatch):
        """QAAgent.run passes the spec to the loop and settles a wrong test."""
        import agents.qa.agent as mod
        seen = {}

        def fake_loop(task, cases, analysis, ws, runner, progress_callback=None, spec=None):
            seen["spec"] = spec
            return {"overall_status": "failed", "summary": "0 passed, 1 failed",
                    "results": [_wrong()]}

        monkeypatch.setattr(mod, "run_qa_loop", fake_loop)
        monkeypatch.setattr(mod, "commit_changes", lambda *a, **k: None)
        spec = {"acceptance_criteria": ["a"], "edge_cases": []}
        res = QAAgent().run({"task_id": "t", "workspace_path": str(tmp_path)}, [],
                            test_cases=[{"case_id": "t1"}], spec=spec)
        assert seen["spec"] == spec
        assert res.overall_status == "passed"


# ----------------------------------------------------------------- verifier

class TestVerifierEdgeCases:
    def test_inputs_carry_edge_cases(self):
        pm = SpecResult(acceptance_criteria=["a"], edge_cases=["e"])
        inputs = _verifier_inputs({"task_id": "t"}, {"pm": pm})
        assert inputs["acceptance_criteria"] == ["a"]
        assert inputs["edge_cases"] == ["e"]

    def test_inputs_from_persisted_dict(self):
        task = {"task_id": "t", "spec_json": {"acceptance_criteria": ["a"],
                                              "edge_cases": ["e"]}}
        assert _spec_lists(task, {}) == (["a"], ["e"])

    def test_bad_spec_json_is_empty(self):
        assert _spec_lists({"spec_json": "{not json"}, {}) == ([], [])

    def test_edge_cases_become_checked_criteria(self, tmp_path, monkeypatch):
        import agents.verifier.agent as mod
        captured = {}

        def fake_verify(task, criteria, *a, **k):
            captured["criteria"] = criteria
            return {"criteria": [
                {"criterion": criteria[0], "status": "satisfied"},
                {"criterion": criteria[1], "status": "unmet"},
            ], "oracles": [], "summary": ""}

        monkeypatch.setattr(mod, "verify", fake_verify)
        monkeypatch.setattr(mod, "read_workspace_files", lambda ws, include_tests=False: {})
        monkeypatch.setattr(mod, "filter_workspace_to_plan", lambda f, s: {})
        res = VerifierAgent().run(
            {"task_id": "t", "workspace_path": str(tmp_path)},
            acceptance_criteria=["returns sum"],
            edge_cases=["empty list returns 0", "returns sum", {"case": "None input",
                                                                 "expected": "TypeError"}],
        )
        assert captured["criteria"] == [
            "returns sum",
            "Edge case: empty list returns 0",
            # "returns sum" is already a criterion verbatim: not checked twice
            "Edge case: None input — TypeError",
        ]
        assert res.verdict == "unmet"
        assert res.unmet_criteria == ["Edge case: empty list returns 0"]

    def test_edge_case_dedup_against_criteria_and_cap(self):
        out = VerifierAgent._edge_case_criteria(
            ["Same", "", "same "] + [f"e{i}" for i in range(20)], ["same"])
        assert "Edge case: Same" not in out
        assert len(out) == VerifierAgent.MAX_EDGE_CASES

    def test_edge_cases_alone_are_verified(self, tmp_path, monkeypatch):
        """No acceptance criteria and nothing derivable, but edge cases exist:
        the verifier still checks them instead of passing through."""
        import agents.verifier.agent as mod
        monkeypatch.setattr(mod, "derive_acceptance_criteria", lambda *a, **k: [])
        monkeypatch.setattr(mod, "verify", lambda task, c, *a, **k: {
            "criteria": [{"criterion": c[0], "status": "satisfied"}],
            "oracles": [], "summary": ""})
        monkeypatch.setattr(mod, "read_workspace_files", lambda ws, include_tests=False: {})
        monkeypatch.setattr(mod, "filter_workspace_to_plan", lambda f, s: {})
        res = VerifierAgent().run({"task_id": "t", "workspace_path": str(tmp_path)},
                                  acceptance_criteria=[], edge_cases=["empty"])
        assert res.criteria[0]["criterion"] == "Edge case: empty"


# --------------------------------------------------------------- reflection

class TestReflection:
    def test_runs_against_real_db(self, tmp_path, monkeypatch):
        """Used to raise AttributeError (get_debug_reports_for_task) on every run."""
        from db.manager import DatabaseManager
        from db.schema import init_db
        import agents.reflection.agent as mod

        db_path = str(tmp_path / "t.db")
        init_db(db_path)
        db = DatabaseManager(db_path)
        db.create_task("t1", "build a parser")
        db.update_task_status("t1", "failed")
        db.update_task_fields("t1", last_error="boom")

        seen = {}

        def fake_analyze(**kw):
            seen.update(kw)
            return {"patterns_detected": ["p"], "improvement_suggestions": [],
                    "failure_analysis": [], "summary": "s"}

        monkeypatch.setattr(mod, "analyze_outcomes", fake_analyze)

        class FakeMemory:
            stored = []

            def run(self, **kw):
                return type("R", (), {"memories": []})()

            def _store_single(self, *a, **k):
                self.stored.append(a)

        mem = FakeMemory()
        res = ReflectionAgent(db, mem).run()  # periodic path: recent terminal tasks
        assert isinstance(res, ReflectionResult)
        assert res.patterns_detected == ["p"]
        assert mem.stored  # learning reached memory
        assert "debug_reports" not in seen
        # Periodic reflection must see what the task was and why it failed.
        task = seen["tasks"][0]
        assert task["description"] == "build a parser"
        assert task["last_error"] == "boom"
