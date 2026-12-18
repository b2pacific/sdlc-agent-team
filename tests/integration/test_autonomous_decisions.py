"""Phase 2 — the team makes its own decisions.

Tech-lead decider (utils/decider.py), resolve_or_escalate, cost carried across
resumes, ask_user routing, unattended needs_input expiry and notifications.
All LLM calls are mocked; tests/test_autonomy_live.py covers real judgement.
"""
from __future__ import annotations

import json
import os
import types
from datetime import datetime, timedelta, timezone

import pytest

from utils.result_types import VerificationResult
from tests.integration.conftest import make_task, wired_executor
from tests.integration.test_e2e_self_reliability import _agent, _passing_agents


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    import config
    import orchestrator.pipeline_executor as pe
    import utils.workspace as uw
    monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path / "outputs"))
    monkeypatch.setattr(pe, "WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setattr(uw, "WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setattr(config, "OUTPUTS_DIR", str(tmp_path / "outputs"))
    monkeypatch.setattr(config, "AUTONOMY_LEVEL", "autonomous")
    monkeypatch.setattr(config, "MAX_AUTONOMOUS_DECISIONS", 3)
    import utils.escalation as esc
    monkeypatch.setattr(esc, "call_llm", lambda *a, **k: json.dumps(
        {"question": "Which rounding mode should be used?", "resume_hint": "stuck_stage"}))
    notified = []
    import utils.notify as notify
    monkeypatch.setattr(notify, "human_needed",
                        lambda tid, q, reason="": notified.append((tid, q, reason)) or {})
    return notified


def _decider_reply(monkeypatch, payload, calls=None):
    import utils.decider as dec
    def fake(*a, **k):
        if calls is not None:
            calls.append(a)
        return json.dumps(payload)
    monkeypatch.setattr(dec, "call_llm", fake)


ANSWER = {"decision": "answer", "category": "implementation",
          "answer": "Use banker's rounding (round half to even).",
          "assumption": "Financial-style rounding is acceptable.", "rationale": "convention"}
HUMAN = {"decision": "human", "category": "credentials", "answer": "",
         "assumption": "", "rationale": "needs a production API key"}


def _stuck_verifier_run(db, task_id="t1"):
    make_task(db, task_id, "build a calculator")
    agents = _passing_agents()
    agents["verifier"] = _agent(VerificationResult(verdict="unmet", unmet_criteria=["x"]))
    wired_executor("full_sdlc", db, agents).execute(task_id)
    return agents


# --------------------------------------------------------------------------- decider unit
class TestDecider:
    def test_guardrail_human_category_never_auto_answered(self, monkeypatch):
        from utils import decider
        _decider_reply(monkeypatch, {"decision": "answer", "category": "irreversible",
                                     "answer": "just push it"})
        d = decider.decide({"task_id": "t"}, "push to main?")
        assert d.decision == "human" and not d.answered

    def test_bad_output_defers_to_human(self, monkeypatch):
        import utils.decider as dec
        monkeypatch.setattr(dec, "call_llm", lambda *a, **k: "not json at all")
        assert dec.decide({"task_id": "t"}, "q").decision == "human"

    def test_invalid_level_falls_back_to_autonomous(self, monkeypatch):
        import config
        from utils import decider
        monkeypatch.setattr(config, "AUTONOMY_LEVEL", "yolo")
        assert decider.autonomy_level() == "autonomous"


# --------------------------------------------------------------------------- escalation path
class TestResolveOrEscalate:
    def test_decider_answer_requeues_and_records(self, db, monkeypatch, _isolate, tmp_path):
        _decider_reply(monkeypatch, ANSWER)
        _stuck_verifier_run(db)
        task = db.get_task("t1")
        assert task["status"] == "pending"            # not parked: will resume itself
        assert task["resume_from"] == "verifier"
        assert db.get_pending_clarifications() == []  # no human asked
        assert _isolate == []                         # nobody notified
        ledger = db.get_task_metadata("t1")["autonomous_decisions"]
        assert ledger[-1]["kind"] == "escalation" and ledger[-1]["decision"] == "answer"
        notes = db.list_pending_inbox("t1")
        assert any("banker's rounding" in n["content"] for n in notes)

    def test_resumed_run_sees_decision_and_finishes(self, db, monkeypatch, tmp_path):
        _decider_reply(monkeypatch, ANSWER)
        _stuck_verifier_run(db)
        agents2 = _passing_agents()
        wired_executor("full_sdlc", db, agents2).execute("t1", resume_from="verifier")
        assert db.get_task("t1")["status"] == "qa_passed"
        assert agents2["coding"].calls == 0
        out = json.load(open(tmp_path / "outputs" / "t1.json"))
        assert out["autonomous_decisions"][0]["answer"].startswith("Use banker's")

    def test_human_owned_parks_and_notifies(self, db, monkeypatch, _isolate):
        _decider_reply(monkeypatch, HUMAN)
        _stuck_verifier_run(db)
        assert db.get_task("t1")["status"] == "needs_input"
        assert db.get_pending_clarifications()
        assert _isolate and _isolate[0][0] == "t1"

    def test_decision_budget_bounds_loops(self, db, monkeypatch, _isolate):
        import config
        monkeypatch.setattr(config, "MAX_AUTONOMOUS_DECISIONS", 1)
        calls = []
        _decider_reply(monkeypatch, ANSWER, calls)
        _stuck_verifier_run(db)                                  # decision 1 → resolved
        assert db.get_task("t1")["status"] == "pending"
        agents = _passing_agents()
        agents["verifier"] = _agent(VerificationResult(verdict="unmet", unmet_criteria=["x"]))
        wired_executor("full_sdlc", db, agents).execute("t1", resume_from="verifier")
        assert db.get_task("t1")["status"] == "needs_input"     # budget spent → human
        assert len(calls) == 1
        assert _isolate

    def test_supervised_never_consults_decider(self, db, monkeypatch):
        import config
        monkeypatch.setattr(config, "AUTONOMY_LEVEL", "supervised")
        calls = []
        _decider_reply(monkeypatch, ANSWER, calls)
        _stuck_verifier_run(db)
        assert db.get_task("t1")["status"] == "needs_input" and calls == []


# --------------------------------------------------------------------------- cost
class TestCostAcrossResumes:
    def test_spend_accumulates_and_ceiling_is_human_only(self, db, monkeypatch):
        import orchestrator.pipeline_executor as pe
        from utils import llm_client
        monkeypatch.setattr(pe, "TASK_COST_CEILING_USD", 1.0)
        calls = []
        _decider_reply(monkeypatch, ANSWER, calls)
        make_task(db, "c1", "build a calculator")
        db.set_task_metadata("c1", {"cost_usd_total": 0.7})   # spent in earlier runs
        agents = _passing_agents()
        real_pm = agents["pm"]

        class Spender:
            """PM stage whose LLM spend pushes the task past its $1 ceiling."""
            def run(self, *a, **k):
                llm_client._accum_tokens(10, 10, 0.5)
                return real_pm.run(*a, **k)
        agents["pm"] = Spender()
        wired_executor("full_sdlc", db, agents).execute("c1")
        task = db.get_task("c1")
        assert task["status"] == "needs_input"                 # ceiling → human
        assert agents["coding"].calls == 0                     # stopped before coding
        assert calls == []                                     # decider not consulted
        assert db.get_task_metadata("c1")["cost_usd_total"] == pytest.approx(1.2)

    def test_human_answer_resets_cost_window(self, db):
        from utils import escalation
        make_task(db, "c2", "x")
        db.set_task_metadata("c2", {"cost_usd_total": 2.5})
        db.update_task_fields("c2", status="needs_input")
        assert escalation.resume_escalated_task("c2", "continue", db)
        assert db.get_task_metadata("c2")["cost_baseline_usd"] == pytest.approx(2.5)


# --------------------------------------------------------------------------- ask_user
class TestAskUser:
    def _call(self, db, monkeypatch, reachable):
        from utils.stage_context import StageContext, current_stage
        from utils.tool_runner import ToolRunner
        import utils.approval_gate as ag
        monkeypatch.setattr(ag, "_approver_reachable", lambda: reachable)
        make_task(db, "q1", "build a calculator")
        tok = current_stage.set(StageContext(task_id="q1", agent="coding", db=db))
        try:
            return ToolRunner()._ask_user({"question": "Which rounding mode?"})
        finally:
            current_stage.reset(tok)

    def test_tech_lead_answers_implementation_question(self, db, monkeypatch):
        _decider_reply(monkeypatch, ANSWER)
        res = self._call(db, monkeypatch, reachable=False)
        assert res["answered_by"] == "tech_lead" and "banker" in res["answer"]
        assert db.get_task_metadata("q1")["autonomous_decisions"][0]["kind"] == "ask_user"

    def test_human_owned_without_human_proceeds_conservatively(self, db, monkeypatch):
        _decider_reply(monkeypatch, HUMAN)
        res = self._call(db, monkeypatch, reachable=False)
        assert res["answered_by"] == "nobody" and "Do NOT take the action" in res["note"]

    def test_supervised_without_human_does_not_block(self, db, monkeypatch):
        import config
        import utils.clarification_gate as cg
        monkeypatch.setattr(config, "AUTONOMY_LEVEL", "supervised")
        monkeypatch.setattr(cg, "request_clarification",
                            lambda *a, **k: pytest.fail("must not block with no human"))
        res = self._call(db, monkeypatch, reachable=False)
        assert res["answered_by"] == "nobody"


# --------------------------------------------------------------------------- unattended expiry
class TestUnattendedExpiry:
    def _orch(self, db):
        from orchestrator.orchestrator import Orchestrator
        ns = types.SimpleNamespace(db=db, _on_task_status_change=None)
        return lambda: Orchestrator._expire_unanswered_escalations(ns)

    def _park(self, db, task_id, hours_ago):
        make_task(db, task_id, "x")
        db.update_task_fields(task_id, status="needs_input", escalation_context=json.dumps(
            {"question": "Which AWS account?", "stuck_stage": "coding"}))
        ts = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        db._execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (ts, task_id))

    def test_unattended_expires_old_and_keeps_recent(self, db, monkeypatch, _isolate, tmp_path):
        import config
        monkeypatch.setattr(config, "AUTONOMY_LEVEL", "unattended")
        monkeypatch.setattr(config, "NEEDS_INPUT_TIMEOUT_HOURS", 24)
        self._park(db, "old", 30)
        self._park(db, "new", 1)
        self._orch(db)()
        assert db.get_task("old")["status"] == "failed"
        assert "Which AWS account?" in db.get_task("old")["last_error"]
        assert db.get_task("new")["status"] == "needs_input"
        out = json.load(open(tmp_path / "outputs" / "old.json"))
        assert out["open_question"] == "Which AWS account?"
        assert _isolate[0][0] == "old"

    def test_autonomous_waits_forever(self, db, monkeypatch):
        self._park(db, "old", 300)
        self._orch(db)()
        assert db.get_task("old")["status"] == "needs_input"


# --------------------------------------------------------------------------- notify
class TestNotify:
    def test_desktop_notification_escapes_text(self, monkeypatch):
        import sys
        import config
        import utils.notify as notify
        monkeypatch.setattr(config, "NOTIFY_DESKTOP", True)
        monkeypatch.setattr(sys, "platform", "darwin")
        seen = {}
        monkeypatch.setattr(notify.subprocess, "run",
                            lambda argv, **k: seen.setdefault("argv", argv))
        monkeypatch.setattr(config, "NOTIFY_SENDER_NAME", "SDLC Agent Team")
        assert notify.desktop('Task "x" needs your input', 'needs \\ input "now"')
        script = seen["argv"][2]
        assert '\\"now\\"' in script
        assert 'with title "SDLC Agent Team"' in script
        assert 'subtitle "Task \\"x\\" needs your input"' in script

    def test_suite_never_sends_real_notifications(self):
        """conftest must keep every test from notifying the developer's machine."""
        import config
        assert config.NOTIFY_DESKTOP is False
        assert config.SLACK_APPROVAL_NOTIFY_EMAIL == ""

    def test_disabled_sends_nothing(self, monkeypatch):
        import config
        import utils.notify as notify
        monkeypatch.setattr(config, "NOTIFY_DESKTOP", False)
        monkeypatch.setattr(notify.subprocess, "run",
                            lambda *a, **k: pytest.fail("should not run"))
        assert notify.desktop("t", "m") is False
