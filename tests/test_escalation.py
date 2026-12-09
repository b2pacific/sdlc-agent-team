"""WS4 — non-blocking resumable escalation: module fns, status invariants,
resume rehydration."""
from __future__ import annotations

import json
import os

import pytest


@pytest.fixture
def db(tmp_path):
    os.environ["DB_PATH"] = str(tmp_path / "test.db")
    from db.schema import init_db
    from db.manager import DatabaseManager
    init_db(str(tmp_path / "test.db"))
    return DatabaseManager(str(tmp_path / "test.db"))


# --------------------------------------------------------------- status invariants
class TestStatusInvariants:
    def test_needs_input_is_paused_not_terminal_not_in_progress(self):
        from utils.task_status import (
            TaskStatus, TERMINAL_STATUSES, IN_PROGRESS_STATUSES,
            SUCCESS_TERMINAL_STATUSES,
        )
        assert TaskStatus.NEEDS_INPUT == "needs_input"
        assert TaskStatus.NEEDS_INPUT not in TERMINAL_STATUSES
        assert TaskStatus.NEEDS_INPUT not in IN_PROGRESS_STATUSES
        assert TaskStatus.NEEDS_INPUT not in SUCCESS_TERMINAL_STATUSES

    def test_needs_input_dep_blocks_dependents(self, db):
        db.create_task("parent", "do the thing")
        db.create_task("child", "depends", depends_on=["parent"])
        db.update_task_status("parent", "needs_input")
        assert db.deps_satisfied("child") is False
        db.update_task_status("parent", "completed")
        assert db.deps_satisfied("child") is True

    def test_orphan_sweep_ignores_needs_input(self, db):
        db.create_task("parked", "waiting on human")
        db.update_task_status("parked", "needs_input")
        db.set_dispatched_at("parked")
        # even long past the stale timeout, a needs_input task is not orphaned
        assert "parked" not in db.get_orphaned_tasks(stale_seconds=0)


# ------------------------------------------------------------------- escalate()
def _fake_llm(resume_hint):
    def _call(messages, model=None, agent=None, **kw):
        return json.dumps({"question": "Which database driver should I use?",
                           "resume_hint": resume_hint})
    return _call


class TestEscalate:
    def test_impl_answer_resumes_at_stuck_stage(self, db, monkeypatch):
        import utils.escalation as esc
        monkeypatch.setattr(esc, "call_llm", _fake_llm("stuck_stage"))
        db.create_task("t1", "build a thing")
        cid = esc.escalate("t1", "coding", "compile failed 3x", db,
                           stuck_stage="coding", first_stage="pm")
        assert cid is not None
        task = db.get_task("t1")
        assert task["status"] == "needs_input"
        assert task["resume_from"] == "coding"
        ctx = json.loads(task["escalation_context"])
        assert ctx["stuck_stage"] == "coding"
        assert "database driver" in ctx["question"]
        # clarification record the UI can render
        appr = db.get_approval(cid)
        assert appr["action_type"] == "clarification"
        assert appr["status"] == "pending"

    def test_requirements_answer_resumes_from_first_stage(self, db, monkeypatch):
        import utils.escalation as esc
        monkeypatch.setattr(esc, "call_llm", _fake_llm("requirements"))
        db.create_task("t2", "build a thing")
        esc.escalate("t2", "verifier", "acceptance criteria unmet", db,
                     stuck_stage="verifier", first_stage="pm")
        assert db.get_task("t2")["resume_from"] == "pm"

    def test_llm_failure_falls_back_to_generic_ask(self, db, monkeypatch):
        import utils.escalation as esc

        def _boom(*a, **k):
            raise RuntimeError("llm down")

        monkeypatch.setattr(esc, "call_llm", _boom)
        db.create_task("t3", "build a thing")
        cid = esc.escalate("t3", "qa", "tests keep failing", db,
                           stuck_stage="qa", first_stage="pm")
        assert cid is not None
        task = db.get_task("t3")
        assert task["status"] == "needs_input"
        assert task["resume_from"] == "qa"  # generic fallback → stuck stage


# ------------------------------------------------------- resume_escalated_task()
class TestResume:
    def test_answer_requeues_parked_task(self, db):
        from utils.escalation import resume_escalated_task
        db.create_task("t1", "build a thing")
        db.update_task_fields("t1", status="needs_input", resume_from="coding")
        ok = resume_escalated_task("t1", "use postgres", db)
        assert ok is True
        task = db.get_task("t1")
        assert task["status"] == "pending"
        assert task["resume_from"] == "coding"  # preserved for the executor

    def test_non_parked_task_is_noop(self, db):
        from utils.escalation import resume_escalated_task
        db.create_task("t2", "build a thing")
        db.update_task_status("t2", "building")
        assert resume_escalated_task("t2", "whatever", db) is False
        assert db.get_task("t2")["status"] == "building"


# --------------------------------------------------- executor rehydration + resume
def _mini_executor(db):
    from orchestrator.pipeline_executor import PipelineExecutor
    from utils.result_types import PipelineDefinition, PipelineStage
    pipeline = PipelineDefinition(
        pipeline_type="full_sdlc",
        stages=[PipelineStage(agent="coding"), PipelineStage(agent="reviewer")],
        terminal_status="qa_passed",
    )
    return PipelineExecutor(
        pipeline=pipeline, agents={}, db=db,
        run_with_research=lambda *a, **k: None,
        validate_output=lambda *a, **k: None,
        wipe_workspace=lambda *a, **k: None,
    )


class TestRehydration:
    def test_rehydrates_coding_output_from_build(self, db):
        db.create_task("t1", "build a thing")
        plan_id = db.create_plan("t1", [])
        build_id = db.create_build("t1", plan_id)
        db.update_build(build_id, status="success",
                        completed_steps_json=json.dumps([{"summary": "created foo.py"}]))
        ex = _mini_executor(db)
        # resume at reviewer (idx 1) → coding output should be reconstructed
        outputs = ex._rehydrate_stage_outputs("t1", ex._pipeline.stages, 1)
        assert "coding" in outputs
        assert outputs["coding"].completed_steps == ["created foo.py"]

    def test_no_upstream_needed_returns_empty(self, db):
        db.create_task("t1", "build a thing")
        ex = _mini_executor(db)
        # resume at coding (idx 0) → nothing upstream to rehydrate
        assert ex._rehydrate_stage_outputs("t1", ex._pipeline.stages, 0) == {}

    def test_missing_build_degrades_gracefully(self, db):
        db.create_task("t1", "build a thing")
        ex = _mini_executor(db)
        # resume at reviewer but no build exists → empty, no crash
        assert ex._rehydrate_stage_outputs("t1", ex._pipeline.stages, 1) == {}
