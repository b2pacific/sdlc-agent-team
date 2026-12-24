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
    monkeypatch.setattr(mod, "recheck_tests", lambda *a, **k: {})   # no real model call
    # avoid real FS scan overhead / interference
    monkeypatch.setattr(mod, "read_task_files", lambda task, include_tests=False: {})


class TestVerdict:
    def test_no_criteria_and_nothing_derivable_passes_through(self, tmp_path, monkeypatch):
        _patch_verify(monkeypatch, {"criteria": [], "oracles": []})
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=[])
        assert res.verdict == "verified"
        assert res.summary == "No acceptance criteria to verify."

    def test_no_spec_derives_criteria_and_verifies(self, tmp_path, monkeypatch):
        """build_and_test has no PM stage: criteria come from the description."""
        import agents.verifier.agent as mod
        seen = {}

        def fake_verify(task, criteria, *a, **k):
            seen.update(criteria=criteria, derive=k["derive"])
            return {"criteria": [{"criterion": "get returns None", "status": "unmet"}],
                    "oracles": []}

        _patch_verify(monkeypatch, None)
        monkeypatch.setattr(mod, "verify", fake_verify)
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=[])
        assert seen == {"criteria": [], "derive": True}
        assert res.verdict == "unmet"
        assert "derived from the task description" in res.summary

    def test_an_answer_without_requirements_is_an_error_not_a_pass(self, monkeypatch):
        import agents.verifier.llm as llm
        monkeypatch.setattr(llm, "call_llm", lambda *a, **k: '{"criteria": []}')
        with pytest.raises(ValueError, match="requirements"):
            llm.verify({"description": "d"}, [], {}, [], {}, derive=True)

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
        # Oracles are throwaway probes: removed so they are never committed/pushed.
        assert not os.path.exists(os.path.join(str(tmp_path), "oracle_ok.txt"))

    def test_oracle_never_overwrites_an_existing_file(self, tmp_path, monkeypatch):
        (tmp_path / "test_core.py").write_text("REAL TESTS")
        _patch_verify(monkeypatch, {
            "criteria": [{"criterion": "c", "status": "satisfied", "evidence": "", "reason": ""}],
            "oracles": [{"criterion": "c", "feasible": True, "path": "test_core.py",
                         "content": "clobber", "run_command": "exit 0", "skip_reason": ""}],
            "summary": "",
        })
        res = VerifierAgent().run(_task(tmp_path), acceptance_criteria=["c"])
        assert (tmp_path / "test_core.py").read_text() == "REAL TESTS"
        assert res.oracles[0]["executed"] is False
        assert "already exists" in res.oracles[0]["skip_reason"]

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


class TestOracleCommandNormalization:
    """Live eval: the model wrote `cd '<project root>' && pytest …` for every oracle."""

    @pytest.mark.parametrize("cmd,expected", [
        ("cd '/elsewhere/project' && python3 -m pytest -q o.py", "python3 -m pytest -q o.py"),
        ('cd "/a b/c" && cd /tmp && pytest o.py', "pytest o.py"),
        ("cd .. ; pytest o.py", "pytest o.py"),
        ("python3 -m pytest -q o.py", "python3 -m pytest -q o.py"),
    ])
    def test_strips_hops_out_of_workspace(self, tmp_path, cmd, expected):
        assert VerifierAgent._normalize_oracle_command(cmd, str(tmp_path)) == expected

    def test_keeps_hop_into_workspace_subdir(self, tmp_path):
        (tmp_path / "pkg").mkdir()
        cmd = "cd pkg && pytest o.py"
        assert VerifierAgent._normalize_oracle_command(cmd, str(tmp_path)) == cmd

    def test_cd_to_workspace_itself_is_dropped(self, tmp_path):
        cmd = f"cd '{tmp_path}' && pytest o.py"
        assert VerifierAgent._normalize_oracle_command(cmd, str(tmp_path)) == "pytest o.py"

    def test_oracle_with_project_root_cd_now_runs(self, tmp_path):
        """End-to-end through _run_oracles with a real (sandboxed) shell."""
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        spec = {"criterion": "add works", "feasible": True, "path": "verify_oracle_1.py",
                "content": "from calc import add\nassert add(2, 3) == 5\n",
                "run_command": "cd '/definitely/not/the/workspace' && python3 verify_oracle_1.py"}
        res = VerifierAgent()._run_oracles("t1", str(tmp_path), [spec])
        assert res[0]["executed"] and res[0]["passed"] is True, res[0]


def test_verifier_model_is_pinned_apart_from_the_tier():
    """Sonnet 5.6 at the smart tier's effort is the setup eval/bug_catch tested."""
    import config
    from utils.model_router import AGENT_TIERS
    assert config.CLAUDE_CODE_AGENT_MODEL_OVERRIDES["verifier"].startswith("claude-")
    assert AGENT_TIERS["verifier"] == "smart"
