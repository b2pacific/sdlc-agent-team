"""Tests for round-2 reliability fixes (issues found by the post-fix eval re-run).

- Fix A: verifier oracle-PASS clears a criterion.
- Fix B: StageTimeoutError classified RETRY_ONCE_THEN_ABORT; per-stage budget wrapper.
- Fix C: registry invariant (every template-stage agent is instantiated); research
  substance predicate.
- Fix D: escalation writes an authoritative output artifact.
"""
from __future__ import annotations

import os
import tempfile
import time

import pytest


# ---------------------------------------------------------------------------
# Fix A — verifier oracle-PASS authoritative
# ---------------------------------------------------------------------------

class TestVerifierComputeUnmet:
    def _cu(self, criteria, oracles):
        from agents.verifier.agent import VerifierAgent
        return VerifierAgent._compute_unmet(criteria, oracles)

    def test_passing_oracle_clears_llm_unmet(self):
        # The exact eval bug: traceability says unmet, oracle says pass → met.
        criteria = [{"criterion": "tests included", "status": "unmet"}]
        oracles = [{"criterion": "tests included", "executed": True, "passed": True}]
        assert self._cu(criteria, oracles) == []

    def test_failing_oracle_still_unmet(self):
        criteria = [{"criterion": "x", "status": "satisfied"}]
        oracles = [{"criterion": "x", "executed": True, "passed": False}]
        assert self._cu(criteria, oracles) == ["x"]

    def test_llm_unmet_with_no_oracle_stays_unmet(self):
        criteria = [{"criterion": "y", "status": "unmet"}]
        assert self._cu(criteria, []) == ["y"]


# ---------------------------------------------------------------------------
# Fix B — stage timeout classification + budget wrapper
# ---------------------------------------------------------------------------

class TestStageTimeoutClassification:
    def test_stage_timeout_is_retry_once_then_abort(self):
        from orchestrator.failure_classifier import (
            classify_stage_failure, StageTimeoutError, FailureKind,
        )
        kind, backoff = classify_stage_failure(StageTimeoutError("slow"))
        assert kind == FailureKind.RETRY_ONCE_THEN_ABORT


class TestBudgetWrapper:
    def _executor(self, budget_override=None):
        # Build a minimal PipelineExecutor-like object exercising _call_with_budget.
        from orchestrator.pipeline_executor import PipelineExecutor
        from utils.result_types import PipelineDefinition, PipelineStage
        pipe = PipelineDefinition(pipeline_type="t", stages=[PipelineStage(agent="pm")])
        ex = PipelineExecutor(
            pipeline=pipe, agents={}, db=None,
            run_with_research=lambda fn, *a, **k: fn(*a, **k),
            validate_output=lambda *a, **k: None,
            wipe_workspace=lambda *a, **k: None,
        )
        return ex

    def test_fast_call_returns_normally(self, monkeypatch):
        ex = self._executor()
        monkeypatch.setattr(ex._invoker, "call", lambda *a, **k: "ok")
        # 'pm' is not in overrides → default budget (>0); fast call returns.
        assert ex._call_with_budget("pm", {}, "t1", None) == "ok"

    def test_slow_call_raises_stage_timeout(self, monkeypatch):
        import config
        from orchestrator.failure_classifier import StageTimeoutError
        ex = self._executor()
        # Force a tiny budget for a made-up agent name via the overrides map.
        monkeypatch.setitem(config.STAGE_WALLCLOCK_BUDGET_OVERRIDES, "slowpoke", 1)
        # Re-import the bound name inside the module (executor reads the module global).
        import orchestrator.pipeline_executor as pe
        monkeypatch.setitem(pe.STAGE_WALLCLOCK_BUDGET_OVERRIDES, "slowpoke", 1)
        monkeypatch.setattr(ex._invoker, "call", lambda *a, **k: time.sleep(5) or "late")
        with pytest.raises(StageTimeoutError):
            ex._call_with_budget("slowpoke", {}, "t1", None)


# ---------------------------------------------------------------------------
# Fix C — registry invariant + research substance predicate
# ---------------------------------------------------------------------------

class TestRegistryInvariant:
    def test_every_template_agent_is_instantiated(self):
        # Constructing the orchestrator runs the boot invariant; this is the test
        # that would have caught the unwired research_deep agents.
        from db.schema import initialize_db
        from db.manager import DatabaseManager
        from orchestrator.orchestrator import Orchestrator
        d = os.path.join(tempfile.mkdtemp(), "inv.db")
        initialize_db(d)
        orch = Orchestrator(DatabaseManager(d))
        from orchestrator.router import PIPELINE_TEMPLATES
        template_agents = {s.agent for defn in PIPELINE_TEMPLATES.values()
                           for s in defn.stages}
        assert template_agents <= set(orch._agents)
        assert "research_investigator" in orch._agents
        assert "research_synthesizer" in orch._agents


class TestResearchSubstancePredicate:
    def _p(self, insights, sources):
        from orchestrator.failure_predicates import research_result_empty
        from utils.result_types import ResearchResult
        return research_result_empty(
            ResearchResult(insights=insights, sources=sources, summary="")
        )

    def test_empty_is_failure(self):
        assert self._p([], []) is True

    def test_with_insights_is_ok(self):
        assert self._p(["a real insight"], []) is False

    def test_with_sources_is_ok(self):
        assert self._p([], ["https://x"]) is False


# ---------------------------------------------------------------------------
# Fix D — escalation writes an authoritative output artifact
# ---------------------------------------------------------------------------

class TestEscalationWritesOutput:
    def test_status_output_written(self, monkeypatch, tmp_path):
        import orchestrator.pipeline_executor as pe
        from orchestrator.pipeline_executor import PipelineExecutor
        from utils.result_types import PipelineDefinition, PipelineStage
        monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path))
        pipe = PipelineDefinition(pipeline_type="full_sdlc",
                                  stages=[PipelineStage(agent="pm")])
        ex = PipelineExecutor(
            pipeline=pipe, agents={}, db=None,
            run_with_research=lambda fn, *a, **k: fn(*a, **k),
            validate_output=lambda *a, **k: None,
            wipe_workspace=lambda *a, **k: None,
        )
        ex._write_status_output("t1", "needs_input", "verifier", "stuck on criterion X")
        import json
        payload = json.load(open(os.path.join(str(tmp_path), "t1.json")))
        assert payload["status"] == "needs_input"
        assert payload["stuck_stage"] == "verifier"
        assert payload["pipeline_type"] == "full_sdlc"
