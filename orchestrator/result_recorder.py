from __future__ import annotations
"""ResultRecorder — persists per-stage outputs to the database."""
import json
import logging

from utils.capabilities import enforce_capability, CapabilityViolation

logger = logging.getLogger(__name__)

_WRITE_RESOURCE = {
    "pm": "spec", "planner": "plans", "builder": "workspace", "coding": "workspace",
    "reviewer": "reviews",
    "test_designer": "test_designs", "qa": "qa_reports",
    "debugger": "workspace",
    "evidence_collector": "artifacts",
    "review_synthesizer": "reviews",
}


class ResultRecorder:
    """Writes each stage's output to the appropriate DB table(s)."""

    def __init__(self, db):
        self._db = db

    def record(self, agent_name: str, result, task_id: str, ctx) -> None:
        from utils.result_types import (
            SpecResult, PlanResult, BuildResult, CodingResult, ReviewResult,
            QAResult, TestDesignResult, DebugResult,
            ProductivityResult, ContentResult,
            EvidenceBundle,
            BriefingResult, KnowledgeIngestResult, KnowledgeQueryResult,
        )

        write_res = _WRITE_RESOURCE.get(agent_name)
        if write_res:
            try:
                enforce_capability(agent_name, "write", write_res)
            except CapabilityViolation as e:
                self._db.log_capability_use(
                    task_id, agent_name, f"write_{write_res}", str(e), violation=True
                )
                raise

        if agent_name == "pm" and isinstance(result, SpecResult):
            self._db.update_task_spec(task_id, result.raw)

        elif agent_name == "planner" and isinstance(result, PlanResult):
            ctx.plan_id = self._db.create_plan(task_id, result.steps)

        elif agent_name == "builder" and isinstance(result, BuildResult):
            if ctx.plan_id is not None:
                ctx.build_id = self._db.create_build(task_id, ctx.plan_id)
                self._db.update_build(
                    ctx.build_id,
                    status="completed" if result.success else "failed",
                    completed_steps_json=json.dumps(result.completed_steps),
                    error=result.error,
                    failed_step=result.failed_step,
                )

        elif agent_name == "coding" and isinstance(result, CodingResult):
            # The unified coding agent has no separate plan row, so record the
            # build with plan_id=None (nullable since the builds migration). This
            # is what makes retry `error_history` (agent_registry._coding_inputs)
            # and escalation-resume rehydration (pipeline_executor) actually have
            # a build row to read — previously nothing persisted for `coding`.
            ctx.build_id = self._db.create_build(task_id, None)
            self._db.update_build(
                ctx.build_id,
                status="completed" if result.success else "failed",
                completed_steps_json=json.dumps(result.completed_steps),
                error=result.error,
            )

        elif agent_name == "evidence_collector" and isinstance(result, EvidenceBundle):
            self._db.save_agent_result(task_id, agent_name, result.model_dump())

        elif agent_name in ("reviewer", "review_synthesizer") and isinstance(result, ReviewResult):
            self._db.save_agent_result(task_id, agent_name, result.model_dump())
            extras = {
                "review_type": result.review_type,
                "scope": result.scope,
                "evidence": [e.model_dump() for e in result.evidence],
                "comparison_tables": [t.model_dump() for t in result.comparison_tables],
                "unresolved_questions": result.unresolved_questions,
                "suggested_followups": result.suggested_followups,
                "emitted_by": agent_name,
            }
            self._db.create_review(
                task_id, ctx.build_id,
                result.verdict, result.summary, result.findings,
                extras=extras,
            )

        elif agent_name == "test_designer" and isinstance(result, TestDesignResult):
            self._db.save_agent_result(task_id, agent_name, result.model_dump())

        elif agent_name == "qa" and isinstance(result, QAResult):
            self._db.save_agent_result(task_id, agent_name, result.model_dump())
            bid = ctx.build_id  # None is valid — build_id is nullable in qa_reports
            report_id = self._db.create_qa_report(
                task_id, bid,
                result.overall_status, result.test_strategy,
                result.summary, result.results,
                test_cases=result.test_cases,
                code_analysis=result.code_analysis,
                assertion_review=result.assertion_review,
                chunk_results=result.chunk_results,
                coverage=result.coverage,
            )
            if result.test_cases:
                self._db.save_test_cases(report_id, task_id, result.test_cases)

        elif agent_name == "debugger" and isinstance(result, DebugResult):
            qa_report = self._db.get_latest_qa_report(task_id)
            qa_id = qa_report["id"] if qa_report else 0
            self._db.create_debug_report(task_id, qa_id, result.patch_plan)

        elif isinstance(result, (ProductivityResult, ContentResult)):
            self._db.save_agent_result(task_id, agent_name, result.model_dump())

        elif isinstance(result, (BriefingResult, KnowledgeIngestResult, KnowledgeQueryResult)):
            self._db.save_agent_result(task_id, agent_name, result.model_dump())

        elif agent_name in ("reference_agent", "comparator"):
            self._db.save_agent_result(task_id, agent_name, result.model_dump())
