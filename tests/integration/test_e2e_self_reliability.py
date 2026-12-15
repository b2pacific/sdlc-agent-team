"""End-to-end regression harness for the self-reliability stack.

Runs the REAL machinery — router templates, PipelineExecutor, agent registry,
result recorder, failure predicates, DB — with FAKE agents (canned results, no
LLM / network). Deterministic and fast (<1s), so it's safe to run on every
change:

    python -m pytest tests/integration/test_e2e_self_reliability.py -v

Covers, through the full `full_sdlc` pipeline (pm→coding→reviewer→test_designer
→qa→verifier):

  A. Happy path      — every stage passes → qa_passed, output JSON, verifier ran.
  B. Learning loop   — a seeded memory is recalled + access-logged during the run.
  C. Verifier gate   — unmet verdict loops back to coding, then verified → qa_passed.
  D. Escalation      — exhausted verifier budget → needs_input + clarification + resume_from.
  E. Resume          — answering re-queues (pending) and execute(resume_from=) reaches qa_passed.
  F. Self-monitor    — a run of failed tasks trips the success-rate health alert.
  G. Resume glue     — the persisted pipeline round-trips back into a PipelineDefinition.
"""
from __future__ import annotations

import json
import os

import pytest

from utils.result_types import (
    SpecResult, CodingResult, ReviewResult, QAResult,
    VerificationResult, PipelineDefinition,
)
# Aliased so pytest doesn't try to collect it as a test class (name starts "Test").
from utils.result_types import TestDesignResult as _TestDesignResult
from tests.integration.conftest import make_task, wired_executor


# ---------------------------------------------------------------------------
# Fakes + helpers
# ---------------------------------------------------------------------------

class ScriptedAgent:
    """Returns results in sequence; the last entry repeats. Counts calls."""

    def __init__(self, *results):
        self._results = list(results)
        self.calls = 0

    def run(self, *a, **k):
        self.calls += 1
        return self._results[min(self.calls - 1, len(self._results) - 1)]


def _agent(result):
    return ScriptedAgent(result)


def _spec(criteria=("adds two numbers",)):
    return SpecResult(acceptance_criteria=list(criteria),
                      raw={"acceptance_criteria": list(criteria)})


def _coding():
    return CodingResult(success=True, completed_steps=["created calc.py"], summary="built")


def _review():
    return ReviewResult(verdict="approved", summary="looks good")


def _td():
    return _TestDesignResult(test_cases=[{"name": "test_add"}], summary="1 case")


def _qa():
    return QAResult(overall_status="passed", test_strategy="unit", summary="1 passed")


def _passing_agents():
    return {
        "pm": _agent(_spec()),
        "coding": _agent(_coding()),
        "reviewer": _agent(_review()),
        "test_designer": _agent(_td()),
        "qa": _agent(_qa()),
        "verifier": _agent(VerificationResult(verdict="verified", summary="ok")),
    }


@pytest.fixture(autouse=True)
def _isolate_dirs(tmp_path, monkeypatch):
    """Redirect OUTPUTS_DIR / WORKSPACE_DIR at the modules that import them."""
    import orchestrator.pipeline_executor as pe
    import utils.workspace as uw
    monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path / "outputs"))
    monkeypatch.setattr(pe, "WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setattr(uw, "WORKSPACE_DIR", str(tmp_path / "workspace"))


def _output(tmp_path, task_id):
    return json.load(open(os.path.join(str(tmp_path / "outputs"), f"{task_id}.json")))


# ---------------------------------------------------------------------------
# A. Happy path
# ---------------------------------------------------------------------------

class TestHappyPath:
    def test_full_sdlc_reaches_qa_passed_with_verifier(self, db, tmp_path):
        make_task(db, "hp", "build a calculator that adds two numbers")
        agents = _passing_agents()
        wired_executor("full_sdlc", db, agents).execute("hp")

        assert db.get_task("hp")["status"] == "qa_passed"
        assert agents["verifier"].calls == 1                  # verifier actually ran
        out = _output(tmp_path, "hp")
        assert out["status"] == "qa_passed"
        assert out["result"]["verdict"] == "verified"          # verifier is the terminal stage

    def test_coding_run_persists_a_build(self, db):
        """The coding agent's build is now recorded (was silently dropped), so
        error_history and escalation-resume rehydration have data to read."""
        make_task(db, "cb", "build a calculator")
        wired_executor("full_sdlc", db, _passing_agents()).execute("cb")
        builds = db.get_builds_for_task("cb")
        assert builds, "coding run should persist a build row"
        assert builds[-1]["status"] == "completed"
        assert "created calc.py" in (builds[-1]["completed_steps_json"] or "")


# ---------------------------------------------------------------------------
# B. Closed learning loop (WS1)
# ---------------------------------------------------------------------------

class TestLearningLoop:
    def test_seeded_memory_is_recalled_and_access_logged(self, db):
        # a learning whose content matches a task keyword ("calculator")
        db.store_memory(memory_type="semantic", category="build",
                        content="For a calculator, prefer integer arithmetic.",
                        tags=["calculator"], source_task_id="past")
        make_task(db, "ml", "build a calculator that adds numbers")
        wired_executor("full_sdlc", db, _passing_agents()).execute("ml")

        # recall() ran in the pm/coding/test_designer/verifier resolvers and
        # logged access — the previously-dormant relevance loop now has data.
        assert db.get_memories_accessed_for_task("ml"), \
            "expected recalled memories to be access-logged for the task"


# ---------------------------------------------------------------------------
# C. Verifier gate + loop-back (WS3)
# ---------------------------------------------------------------------------

class TestVerifierGate:
    def test_unmet_loops_back_to_coding_then_passes(self, db):
        make_task(db, "vg", "build a calculator")
        agents = _passing_agents()
        # unmet first, verified on the retry after looping through coding again
        agents["verifier"] = ScriptedAgent(
            VerificationResult(verdict="unmet", unmet_criteria=["adds two numbers"]),
            VerificationResult(verdict="verified", summary="fixed"),
        )
        wired_executor("full_sdlc", db, agents).execute("vg")

        assert db.get_task("vg")["status"] == "qa_passed"
        assert agents["verifier"].calls == 2      # ran, failed, re-ran after loop-back
        assert agents["coding"].calls == 2         # coding re-invoked on the loop-back


# ---------------------------------------------------------------------------
# D. Escalation on exhaustion (WS4)
# ---------------------------------------------------------------------------

class TestEscalation:
    def test_exhausted_verifier_parks_needs_input(self, db, monkeypatch):
        # stub the escalation LLM so no network; implementation-level → stuck stage
        import utils.escalation as esc
        monkeypatch.setattr(esc, "call_llm", lambda *a, **k: json.dumps(
            {"question": "Which rounding mode?", "resume_hint": "stuck_stage"}))

        make_task(db, "esc", "build a calculator")
        agents = _passing_agents()
        agents["verifier"] = _agent(VerificationResult(verdict="unmet",
                                                       unmet_criteria=["x"]))
        wired_executor("full_sdlc", db, agents).execute("esc")

        task = db.get_task("esc")
        assert task["status"] == "needs_input"          # parked, not failed
        assert task["resume_from"] == "verifier"         # resume at the stuck stage
        assert db.get_pending_clarifications(), "expected a clarification for the human"
        # VERIFIER_MAX_RETRIES=2 → 1 initial + 2 retries = 3 verifier runs
        assert agents["verifier"].calls == 3


# ---------------------------------------------------------------------------
# E. Resume after answer (WS4)
# ---------------------------------------------------------------------------

class TestResume:
    def test_answer_requeues_and_resume_reaches_qa_passed(self, db, monkeypatch):
        import utils.escalation as esc
        monkeypatch.setattr(esc, "call_llm", lambda *a, **k: json.dumps(
            {"question": "Which rounding mode?", "resume_hint": "stuck_stage"}))

        make_task(db, "rz", "build a calculator")
        agents = _passing_agents()
        agents["verifier"] = _agent(VerificationResult(verdict="unmet", unmet_criteria=["x"]))
        wired_executor("full_sdlc", db, agents).execute("rz")
        assert db.get_task("rz")["status"] == "needs_input"

        # human answers → task flips to pending, resume_from preserved
        assert esc.resume_escalated_task("rz", "use banker's rounding", db) is True
        assert db.get_task("rz")["status"] == "pending"

        # re-run resuming at the stuck stage; verifier now passes
        agents2 = _passing_agents()
        wired_executor("full_sdlc", db, agents2).execute("rz", resume_from="verifier")

        assert db.get_task("rz")["status"] == "qa_passed"
        # resumed at verifier — upstream stages were NOT re-run
        assert agents2["pm"].calls == 0
        assert agents2["coding"].calls == 0
        assert agents2["verifier"].calls == 1


# ---------------------------------------------------------------------------
# F. Self-monitoring (WS2)
# ---------------------------------------------------------------------------

class TestSelfMonitor:
    def test_low_success_rate_fires_alert(self, db):
        from agents.self_monitor.agent import SelfMonitorAgent
        for i in range(8):
            db.create_task(f"f{i}", "x")
            db.update_task_status(f"f{i}", "failed")
        result = SelfMonitorAgent(db).run()
        assert any(a.content.startswith("[success_rate]") for a in result.alerts)


# ---------------------------------------------------------------------------
# G. Resume glue — persisted pipeline round-trips (WS4)
# ---------------------------------------------------------------------------

class TestPersistedPipelineRoundTrip:
    def test_saved_pipeline_rebuilds(self, db):
        from orchestrator.router import PIPELINE_TEMPLATES
        tmpl = PIPELINE_TEMPLATES["full_sdlc"]
        db.create_task("pp", "x")
        db.save_pipeline("pp", tmpl.pipeline_type, tmpl.model_dump_json())

        persisted = db.get_pipeline("pp")
        rebuilt = PipelineDefinition.model_validate_json(persisted["stages_json"])
        assert [s.agent for s in rebuilt.stages] == [s.agent for s in tmpl.stages]
        assert rebuilt.stages[-1].agent == "deliver"           # opt-in delivery (Phase 3)
        assert rebuilt.stages[-2].agent == "verifier"
