"""WS3 — Verifier: traceability verdict, independent-oracle execution, safety."""
from __future__ import annotations

import os

import pytest

from agents.verifier.agent import VerifierAgent
from orchestrator.failure_predicates import verifier_unmet
from utils.result_types import VerificationResult


def _task(tmp_path):
    return {"task_id": "t1", "description": "build a calculator",
            "workspace_path": str(tmp_path)}


def _patch_verify(monkeypatch, payload):
    import agents.verifier.agent as mod
    monkeypatch.setattr(mod, "verify", lambda *a, **k: payload)
    # avoid real FS scan overhead / interference
    monkeypatch.setattr(mod, "read_workspace_files", lambda ws, include_tests=False: {})
    monkeypatch.setattr(mod, "filter_workspace_to_plan", lambda files, steps: {})


class TestVerdict:
    def test_no_criteria_and_nothing_derivable_passes_through(self, tmp_path, monkeypatch):
        import agents.verifier.agent as mod
        monkeypatch.setattr(mod, "derive_acceptance_criteria", lambda *a, **k: [])
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=[])
        assert res.verdict == "verified"

    def test_no_spec_derives_criteria_and_verifies(self, tmp_path, monkeypatch):
        """build_and_test has no PM stage: criteria come from the description."""
        import agents.verifier.agent as mod
        monkeypatch.setattr(mod, "derive_acceptance_criteria",
                            lambda *a, **k: ["get on missing key returns None"])
        seen = {}

        def fake_verify(task, criteria, *a, **k):
            seen["criteria"] = criteria
            return {"criteria": [{"criterion": criteria[0], "status": "unmet"}],
                    "oracles": []}

        _patch_verify(monkeypatch, None)
        monkeypatch.setattr(mod, "verify", fake_verify)
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=[])
        assert seen["criteria"] == ["get on missing key returns None"]
        assert res.verdict == "unmet"
        assert "derived from the task description" in res.summary

    def test_derivation_failure_passes_through(self, tmp_path, monkeypatch):
        import agents.verifier.agent as mod

        def boom(*a, **k):
            raise ValueError("bad json")

        monkeypatch.setattr(mod, "derive_acceptance_criteria", boom)
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=[])
        assert res.verdict == "verified"

    def test_all_satisfied_is_verified(self, tmp_path, monkeypatch):
        _patch_verify(monkeypatch, {
            "criteria": [{"criterion": "adds two numbers", "status": "satisfied",
                          "evidence": "test_add", "reason": ""}],
            "oracles": [{"criterion": "adds two numbers", "feasible": False,
                         "skip_reason": "covered by unit test"}],
            "summary": "looks good",
        })
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=["adds two numbers"])
        assert res.verdict == "verified"
        assert res.unmet_criteria == []

    def test_unmet_criterion_flips_verdict(self, tmp_path, monkeypatch):
        _patch_verify(monkeypatch, {
            "criteria": [{"criterion": "handles divide by zero", "status": "unmet",
                          "evidence": "", "reason": "no guard found"}],
            "oracles": [{"criterion": "handles divide by zero", "feasible": False,
                         "skip_reason": "n/a"}],
            "summary": "gap",
        })
        res = VerifierAgent().run(_task(tmp_path),
                                  acceptance_criteria=["handles divide by zero"])
        assert res.verdict == "unmet"
        assert "handles divide by zero" in res.unmet_criteria


class TestOracleExecution:
    def test_passing_oracle_keeps_verified(self, tmp_path, monkeypatch):
        _patch_verify(monkeypatch, {
            "criteria": [{"criterion": "returns sum", "status": "satisfied",
                          "evidence": "code", "reason": ""}],
            "oracles": [{"criterion": "returns sum", "feasible": True,
                         "path": "oracle_ok.txt", "content": "x",
                         "run_command": "exit 0", "skip_reason": ""}],
            "summary": "",
        })
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=["returns sum"])
        assert res.verdict == "verified"
        o = res.oracles[0]
        assert o["executed"] is True and o["passed"] is True
        assert os.path.exists(os.path.join(str(tmp_path), "oracle_ok.txt"))

    def test_failing_oracle_flips_verdict(self, tmp_path, monkeypatch):
        # traceability thought it was satisfied, but the independent oracle fails
        _patch_verify(monkeypatch, {
            "criteria": [{"criterion": "returns sum", "status": "satisfied",
                          "evidence": "code", "reason": ""}],
            "oracles": [{"criterion": "returns sum", "feasible": True,
                         "path": "oracle_bad.txt", "content": "x",
                         "run_command": "exit 1", "skip_reason": ""}],
            "summary": "",
        })
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=["returns sum"])
        assert res.verdict == "unmet"
        assert "returns sum" in res.unmet_criteria
        assert res.oracles[0]["passed"] is False

    def test_infeasible_oracle_is_skipped_not_run(self, tmp_path, monkeypatch):
        _patch_verify(monkeypatch, {
            "criteria": [{"criterion": "calls stripe", "status": "partial",
                          "evidence": "", "reason": ""}],
            "oracles": [{"criterion": "calls stripe", "feasible": False,
                         "skip_reason": "needs external service"}],
            "summary": "",
        })
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=["calls stripe"])
        assert res.verdict == "verified"  # partial (not unmet) + no failed oracle
        assert res.oracles[0]["executed"] is False
        assert res.oracles[0]["skip_reason"]


class TestSafety:
    def test_safe_join_rejects_traversal_and_absolute(self, tmp_path):
        ws = str(tmp_path)
        assert VerifierAgent._safe_join(ws, "../evil.py") is None
        assert VerifierAgent._safe_join(ws, "/etc/passwd") is None
        ok = VerifierAgent._safe_join(ws, "sub/dir/test.py")
        assert ok is not None and ok.startswith(ws)

    def test_unsafe_oracle_path_not_executed(self, tmp_path, monkeypatch):
        _patch_verify(monkeypatch, {
            "criteria": [{"criterion": "c", "status": "satisfied", "evidence": "e", "reason": ""}],
            "oracles": [{"criterion": "c", "feasible": True, "path": "../escape.py",
                         "content": "x", "run_command": "exit 0", "skip_reason": ""}],
            "summary": "",
        })
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=["c"])
        assert res.oracles[0]["executed"] is False


class TestPredicate:
    def test_verifier_unmet_predicate(self):
        assert verifier_unmet(VerificationResult(verdict="unmet")) is True
        assert verifier_unmet(VerificationResult(verdict="verified")) is False
        assert verifier_unmet("not a result") is False
