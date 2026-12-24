from __future__ import annotations
"""
Agent Registry — replaces the hardcoded dicts in pipeline_executor.py.

Each agent registers itself with an AgentRegistration that contains:
- output_type   : expected Pydantic result class
- status_label  : task status written to DB when this stage starts
- resolve_inputs: (task, stage_outputs) -> dict of kwargs for agent.run()
- is_failure    : (result) -> bool
- research_eligible: whether to wrap with the research loop
- format_for_chat  : (result) -> human-readable string (optional)

All existing SDLC agents are registered at module import time.
New agents (productivity, content, etc.) call registry.register() in their own modules.
"""
import json
from dataclasses import dataclass, field
from typing import Callable, Optional, Type

from config import MAX_REPLAN_ATTEMPTS
from utils.result_types import (
    SpecResult, ReviewResult,
    QAResult, ResearchResult, ResearchEvidenceBundle, TestDesignResult,
    BriefingResult, KnowledgeIngestResult, KnowledgeQueryResult,
    ReviewPlan, ReviewPlanStep, EvidenceBundle, CodingResult,
    VerificationResult,
    DeliveryResult, ContextBundle, DecompositionResult, MonitorCheckResult,
)


class PipelineWiringError(RuntimeError):
    """Raised when a required upstream stage output is absent at runtime.

    The validator catches wiring errors at startup; this covers the edge case
    where a skip predicate fires and the output was never produced despite the
    pipeline definition being structurally valid.
    """


@dataclass
class AgentRegistration:
    name: str
    output_type: type
    status_label: str
    resolve_inputs: Callable       # (task, stage_outputs) -> dict
    is_failure: Callable           # (result) -> bool
    research_eligible: bool = False
    format_for_chat: Optional[Callable] = None  # (result) -> str
    # Stage names whose outputs must be present before this agent runs.
    # The pipeline validator checks this statically at startup; the executor
    # enforces it at runtime with a PipelineWiringError.
    required_inputs: list = field(default_factory=list)


class AgentRegistry:
    def __init__(self):
        self._registrations: dict[str, AgentRegistration] = {}

    def register(self, reg: AgentRegistration):
        self._registrations[reg.name] = reg

    def get(self, name: str) -> Optional[AgentRegistration]:
        return self._registrations.get(name)

    def names(self) -> list[str]:
        return list(self._registrations.keys())

    def in_progress_statuses(self) -> frozenset[str]:
        """All status labels across every registered agent.

        Used by the orphan sweep and startup crash-recovery so that new agents
        automatically participate without requiring a manual update to
        utils/task_status.IN_PROGRESS_STATUSES.
        """
        return frozenset(reg.status_label for reg in self._registrations.values())


# ---------------------------------------------------------------------------
# Global registry instance
# ---------------------------------------------------------------------------

registry = AgentRegistry()

# ---------------------------------------------------------------------------
# Built-in SDLC agent registrations
# ---------------------------------------------------------------------------

def _context_scout_inputs(task, stage_outputs, db=None):
    return {"task": task, "db": db}


def _decomposer_inputs(task, stage_outputs, db=None):
    return {"task": task, "db": db}


def _pm_inputs(task, stage_outputs, db=None):
    from utils import memory_recall, context_recall
    memory_recall.recall(task, "pm", db)
    context_recall.stash(task, stage_outputs)
    return {"task": task}


def _research_inputs(task, stage_outputs, db=None):
    return {
        "query": task["description"],
        "task_id": task["task_id"],
    }


def _research_investigator_inputs(task, stage_outputs, db=None):
    return {
        "query": task["description"],
        "task_id": task["task_id"],
        "task_context": task.get("spec", ""),
    }


def _research_synthesizer_inputs(task, stage_outputs, db=None):
    bundle = stage_outputs.get("research_investigator")
    return {
        "query": task["description"],
        "bundle": bundle,
        "task_id": task["task_id"],
    }


def _build_error_history(builds, plans):
    """Zip failed builds with their plans to produce compact error history."""
    import json as _json
    plan_map = {p["id"]: p for p in plans}
    history = []
    attempt = 0
    for build in builds:
        if build.get("status") != "failed":
            continue
        attempt += 1
        entry = {
            "attempt": attempt,
            "error": build.get("error", "Unknown error"),
            "failed_step": build.get("failed_step"),
            "plan_summary": [],
            "completed_step_outputs": [],
        }
        plan = plan_map.get(build.get("plan_id"))
        if plan and plan.get("steps"):
            for step in plan["steps"]:
                step_type = step.get("type", "unknown")
                inputs = step.get("inputs", {})
                if step_type in ("create_file", "edit_file", "replace_in_file", "read_file"):
                    summary = f"{step_type}(path={inputs.get('path', '?')})"
                elif step_type in ("run_command", "test"):
                    cmd = inputs.get("command", "?")
                    summary = f"{step_type}(command={cmd[:80]})"
                elif step_type == "clone_repo":
                    summary = f"clone_repo(url={inputs.get('url', '?')})"
                else:
                    summary = step_type
                entry["plan_summary"].append(summary)

        # Include stdout from completed steps so the planner sees what was found
        try:
            completed = _json.loads(build.get("completed_steps_json") or "[]")
        except (_json.JSONDecodeError, TypeError):
            completed = []
        failed_at = build.get("failed_step")
        for s in completed:
            step_idx = s.get("step", -1)
            if failed_at is not None and step_idx >= failed_at:
                break
            output = str(s.get("output", "")).strip()
            if len(output) > 20:
                entry["completed_step_outputs"].append({
                    "step": step_idx,
                    "output": output[:600],
                })

        history.append(entry)
    return history


def _coding_inputs(task, stage_outputs, db=None):
    from utils import memory_recall, context_recall
    memory_recall.recall(task, "coding", db)
    context_recall.stash(task, stage_outputs)
    inputs = {
        "task": task,
        "previous_error": task.get("last_error"),
        "retry_count": task.get("retry_count", 0),
        "max_retries": MAX_REPLAN_ATTEMPTS,
        "db": db,
    }
    if db and task.get("retry_count", 0) > 0:
        builds = db.get_builds_for_task(task["task_id"])
        plans = db.get_plans_for_task(task["task_id"])
        inputs["error_history"] = _build_error_history(builds, plans)
    return inputs


def _reviewer_inputs(task, stage_outputs, db=None):
    coding_result = stage_outputs.get("coding") or stage_outputs.get("planner")
    if coding_result is not None and hasattr(coding_result, "completed_steps"):
        plan_steps = coding_result.completed_steps
    elif coding_result is not None and hasattr(coding_result, "steps"):
        plan_steps = coding_result.steps
    else:
        plan_steps = []
    # Feed the reviewer its prior findings + the acceptance criteria so it can
    # judge "were the prior findings resolved?" instead of re-nitpicking fresh
    # each replan loop (the non-convergence root cause). Stashed onto the task
    # dict — read by the prompt via reviewer.llm.format_prior_review_block,
    # mirroring memory_recall / steering (no run() signature change).
    if db is not None:
        try:
            prior = db.get_latest_review(task["task_id"])
            if prior:
                task["_prior_review"] = prior
        except Exception:
            pass
    spec_json = task.get("spec_json") if isinstance(task, dict) else None
    if spec_json:
        try:
            spec = json.loads(spec_json) if isinstance(spec_json, str) else spec_json
            ac = spec.get("acceptance_criteria") if isinstance(spec, dict) else None
            if ac:
                task["_acceptance_criteria"] = ac
        except Exception:
            pass
    return {"task": task, "plan_steps": plan_steps}


def _test_designer_inputs(task, stage_outputs, db=None):
    from utils import memory_recall
    memory_recall.recall(task, "test_designer", db)
    coding_result = stage_outputs.get("coding") or stage_outputs.get("planner")
    if coding_result is not None and hasattr(coding_result, "completed_steps"):
        plan_steps = coding_result.completed_steps
    elif coding_result is not None and hasattr(coding_result, "steps"):
        plan_steps = coding_result.steps
    else:
        plan_steps = []
    return {"task": task, "plan_steps": plan_steps}


def _spec_lists(task, stage_outputs) -> tuple[list, list]:
    """(acceptance_criteria, edge_cases) from the fresh PM output if this run
    has one, else the spec persisted on the task (dict from get_task, or a raw
    JSON string). Empty lists when the pipeline has no spec stage."""
    pm_out = stage_outputs.get("pm")
    if pm_out is not None and hasattr(pm_out, "acceptance_criteria"):
        return (list(pm_out.acceptance_criteria or []),
                list(getattr(pm_out, "edge_cases", None) or []))
    spec = task.get("spec_json") if isinstance(task, dict) else None
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except Exception:
            spec = None
    if not isinstance(spec, dict):
        return [], []
    return (list(spec.get("acceptance_criteria") or []),
            list(spec.get("edge_cases") or []))


def _qa_inputs(task, stage_outputs, db=None):
    coding_result = stage_outputs.get("coding") or stage_outputs.get("planner")
    if coding_result is not None and hasattr(coding_result, "completed_steps"):
        plan_steps = coding_result.completed_steps
    elif coding_result is not None and hasattr(coding_result, "steps"):
        plan_steps = coding_result.steps
    else:
        plan_steps = []
    designer_result = stage_outputs.get("test_designer")
    inputs = {"task": task, "plan_steps": plan_steps}
    # The spec is what lets QA tell a wrong test from wrong code: without it, a
    # test whose expectation contradicts the spec looks like a code bug and
    # sends correct code back to coding.
    acceptance, edge_cases = _spec_lists(task, stage_outputs)
    if acceptance or edge_cases:
        inputs["spec"] = {"acceptance_criteria": acceptance,
                          "edge_cases": edge_cases}
    # After a fix, QA re-runs the tests it already wrote instead of writing the
    # same cases into yet another file.
    if db is not None and task.get("retry_count", 0) > 0:
        report = db.get_latest_qa_report(task["task_id"])
        if report:
            inputs["previous_report"] = {"summary": report.get("summary", ""),
                                         "results": report.get("results") or []}
    if designer_result is not None:
        inputs["test_cases"] = designer_result.test_cases
        inputs["code_analysis"] = designer_result.code_analysis
    return inputs


def _case_titles(cases) -> list:
    """What each test case covers. The verifier sees the test files themselves;
    the full designs were a large part of its input and repeat them."""
    return [{k: c[k] for k in ("case_id", "scenario", "target") if c.get(k)}
            for c in cases or [] if isinstance(c, dict)]


def _verifier_inputs(task, stage_outputs, db=None):
    """Inputs for the acceptance-criteria verifier.

    Deliberately DB-backed (spec → task.spec_json, QA → latest report) so an
    escalation resume that starts at 'verifier' needs no upstream rehydration —
    it reads what it needs straight from persisted state.
    """
    from utils import memory_recall
    memory_recall.recall(task, "verifier", db)

    # Acceptance criteria + edge cases: fresh PM output if present, else the
    # persisted spec.
    acceptance, edge_cases = _spec_lists(task, stage_outputs)

    # QA summary: fresh QA output if present, else the latest persisted report.
    qa_summary: dict = {}
    qa_out = stage_outputs.get("qa")
    if qa_out is not None and hasattr(qa_out, "overall_status"):
        qa_summary = {
            "overall_status": qa_out.overall_status,
            "summary": getattr(qa_out, "summary", ""),
            "test_cases": _case_titles(getattr(qa_out, "test_cases", [])),
        }
    elif db is not None:
        import json as _json
        rep = db.get_latest_qa_report(task["task_id"])
        if rep:
            qa_summary = {
                "overall_status": rep.get("overall_status", ""),
                "summary": rep.get("summary", ""),
                "test_cases": _case_titles(_json.loads(rep.get("test_cases_json") or "[]")),
            }

    coding_result = stage_outputs.get("coding") or stage_outputs.get("planner")
    plan_steps = getattr(coding_result, "completed_steps", None) or []

    return {
        "task": task,
        "acceptance_criteria": acceptance,
        "edge_cases": edge_cases,
        "qa_summary": qa_summary,
        "plan_steps": plan_steps,
    }


def _evidence_collector_inputs(task, stage_outputs, db=None):
    """Resolve inputs for the merged Evidence Collector.

    When the task has been re-queued (chat.escalate_review or a manual
    re-run), there's a prior review and evidence bundle in the DB. Inject
    them into `context` so the collector can skip already-answered
    questions and target the unresolved ones.
    """
    inputs = {"task": task}
    if db is not None:
        prior_review = db.get_latest_review(task["task_id"])
        prior_evidence = db.get_latest_evidence_bundle(task["task_id"])
        context: dict = {}
        if prior_review:
            context["prior_review"] = prior_review
        if prior_evidence:
            context["prior_evidence"] = prior_evidence
        if context:
            inputs["context"] = context
    return inputs


def _review_synthesizer_inputs(task, stage_outputs, db=None):
    bundle = stage_outputs.get("evidence_collector")
    # Reconstruct a thin ReviewPlan from the bundle's metadata fields so the
    # Synthesizer sees the same interface it always did — no code changes needed there.
    plan = None
    if bundle is not None:
        plan = ReviewPlan(
            review_type=getattr(bundle, "review_type", "general"),
            scope=getattr(bundle, "scope", {}) or {},
            questions_to_answer=getattr(bundle, "questions_to_answer", []) or [],
            steps=[
                ReviewPlanStep(id=e.id, type=e.type, inputs={"path": e.source},
                               rationale="captured by evidence collector")
                for e in (bundle.evidence or [])
            ],
            summary=getattr(bundle, "notes", ""),
        )
    return {"task": task, "plan": plan, "bundle": bundle}


registry.register(AgentRegistration(
    name="context_scout",
    output_type=ContextBundle,
    status_label="scouting_context",
    resolve_inputs=_context_scout_inputs,
    # The scout never blocks the pipeline: even an empty/degraded bundle is a
    # valid, non-failing outcome. Only a wrong-type return would be a failure,
    # and the agent always returns a ContextBundle.
    is_failure=lambda result: not isinstance(result, ContextBundle),
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="decomposer",
    output_type=DecompositionResult,
    status_label="decomposing",
    resolve_inputs=_decomposer_inputs,
    is_failure=lambda result: not isinstance(result, DecompositionResult),
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="pm",
    output_type=SpecResult,
    status_label="spec_generation",
    resolve_inputs=_pm_inputs,
    is_failure=lambda result: False,
    research_eligible=True,
))

registry.register(AgentRegistration(
    name="coding",
    output_type=CodingResult,
    status_label="coding",
    resolve_inputs=_coding_inputs,
    is_failure=lambda result: isinstance(result, CodingResult) and not result.success,
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="reviewer",
    output_type=ReviewResult,
    status_label="reviewing",
    resolve_inputs=_reviewer_inputs,
    # Agent-level failure means "the reviewer failed to do its job" — i.e.
    # it didn't return a well-formed ReviewResult. A `changes_requested` or
    # `commented` verdict is a successful run with an unfavourable answer;
    # whether that answer should trigger replanning is a per-pipeline policy
    # carried on the stage as `failure_predicate="reviewer_verdict_not_approved"`.
    is_failure=lambda result: not isinstance(result, ReviewResult),
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="test_designer",
    output_type=TestDesignResult,
    status_label="designing_tests",
    resolve_inputs=_test_designer_inputs,
    is_failure=lambda result: False,
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="qa",
    output_type=QAResult,
    status_label="qa_running",
    resolve_inputs=_qa_inputs,
    # Agent-level failure means "QA failed to produce a valid report" —
    # not "the tests failed". A QAResult that reports `overall_status="failed"`
    # is a successful QA run with unfavourable findings; whether to route
    # to the debugger is a per-pipeline policy carried on the stage as
    # `failure_predicate="qa_overall_status_not_passed"`.
    is_failure=lambda result: not isinstance(result, QAResult),
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="verifier",
    output_type=VerificationResult,
    status_label="verifying",
    resolve_inputs=_verifier_inputs,
    # Agent-level failure = "verifier failed to produce a valid result". Whether
    # the code satisfies the criteria (verdict) is a pipeline-policy question
    # carried on the stage as failure_predicate="verifier_unmet".
    is_failure=lambda result: not isinstance(result, VerificationResult),
    research_eligible=False,
))

def _delivery_inputs(task, stage_outputs, db=None):
    """QA / verifier outcomes for the PR description (DB fallback on resume)."""
    qa_out = stage_outputs.get("qa")
    qa = ({"overall_status": getattr(qa_out, "overall_status", ""),
           "summary": getattr(qa_out, "summary", "")} if qa_out is not None else None)
    if qa is None and db is not None:
        rep = db.get_latest_qa_report(task["task_id"])
        if rep:
            qa = {"overall_status": rep.get("overall_status", ""),
                  "summary": rep.get("summary", "")}
    ver_out = stage_outputs.get("verifier")
    ver = ({"verdict": getattr(ver_out, "verdict", ""),
            "summary": getattr(ver_out, "summary", "")} if ver_out is not None else None)
    return {"task": task, "qa_summary": qa, "verifier_summary": ver, "db": db}


registry.register(AgentRegistration(
    name="deliver",
    output_type=DeliveryResult,
    status_label="delivering",
    resolve_inputs=_delivery_inputs,
    # CI failure is a policy decision carried on the stage
    # (failure_predicate="delivery_ci_failed"); push/PR errors are not retried.
    is_failure=lambda result: not isinstance(result, DeliveryResult),
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="research",
    output_type=ResearchResult,
    status_label="researching",
    resolve_inputs=_research_inputs,
    is_failure=lambda result: False,
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="research_investigator",
    output_type=ResearchEvidenceBundle,
    status_label="investigating",
    resolve_inputs=_research_investigator_inputs,
    is_failure=lambda result: not isinstance(result, ResearchEvidenceBundle),
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="research_synthesizer",
    output_type=ResearchResult,
    status_label="researching",
    resolve_inputs=_research_synthesizer_inputs,
    is_failure=lambda result: not isinstance(result, ResearchResult),
    research_eligible=False,
    required_inputs=["research_investigator"],
))


# Deep-review pipeline stages (review_deep template).
# evidence_collector reasons and collects in one reactive loop; review_synthesizer produces findings.

registry.register(AgentRegistration(
    name="evidence_collector",
    output_type=EvidenceBundle,
    status_label="evidence_collecting",
    resolve_inputs=_evidence_collector_inputs,
    # Empty bundle is suspicious but not strictly a failure — the Synthesizer
    # will emit a blocked/commented verdict in that case. We only fail when
    # the agent doesn't return the expected type at all.
    is_failure=lambda result: not isinstance(result, EvidenceBundle),
    research_eligible=False,
))

registry.register(AgentRegistration(
    name="review_synthesizer",
    output_type=ReviewResult,
    status_label="reviewing",
    resolve_inputs=_review_synthesizer_inputs,
    is_failure=lambda result: not isinstance(result, ReviewResult),
    research_eligible=False,
))


# ---------------------------------------------------------------------------
# Phase 3 — Productivity
# ---------------------------------------------------------------------------

def _register_productivity():
    from utils.result_types import ProductivityResult

    registry.register(AgentRegistration(
        name="productivity",
        output_type=ProductivityResult,
        status_label="managing_productivity",
        resolve_inputs=lambda task, outputs, db=None: {"task": task},
        is_failure=lambda result: False,
        research_eligible=False,
    ))


_register_productivity()


# ---------------------------------------------------------------------------
# Phase 4 — Content Creator
# ---------------------------------------------------------------------------

def _register_content():
    from utils.result_types import ContentResult

    registry.register(AgentRegistration(
        name="content",
        output_type=ContentResult,
        status_label="creating_content",
        resolve_inputs=lambda task, outputs, db=None: {"task": task},
        is_failure=lambda result: False,
        research_eligible=False,
    ))


_register_content()


# ---------------------------------------------------------------------------
# Phase 6 — Synthesis, Knowledge, Monitor
# ---------------------------------------------------------------------------

def _register_phase6():
    registry.register(AgentRegistration(
        name="synthesis",
        output_type=BriefingResult,
        status_label="briefing",
        resolve_inputs=lambda task, outputs, db=None: {"task": task},
        is_failure=lambda result: False,
        research_eligible=False,
    ))

    registry.register(AgentRegistration(
        name="monitor",
        output_type=MonitorCheckResult,
        status_label="registering_monitor",
        resolve_inputs=lambda task, outputs, db=None: {
            "action": "register_from_text",
            "text": task.get("description", ""),
            "monitor_id": f"mon-{task['task_id']}",
        },
        is_failure=lambda result: not isinstance(result, MonitorCheckResult),
        research_eligible=False,
    ))

    registry.register(AgentRegistration(
        name="knowledge_ingest",
        output_type=KnowledgeIngestResult,
        status_label="knowledge_ingesting",
        resolve_inputs=lambda task, outputs, db=None: {
            "action": "ingest",
            # Parse source info from description: "ingest file:/path/to/doc" or "ingest url:https://..."
            **_parse_knowledge_task(task, "ingest"),
        },
        is_failure=lambda result: isinstance(result, KnowledgeIngestResult) and not result.success,
        research_eligible=False,
    ))

    registry.register(AgentRegistration(
        name="knowledge_query",
        output_type=KnowledgeQueryResult,
        status_label="knowledge_querying",
        resolve_inputs=lambda task, outputs, db=None: {
            "action": "query",
            "query_text": task.get("description", ""),
        },
        is_failure=lambda result: False,
        research_eligible=False,
    ))


def _clean_url(url: str) -> str:
    """Drop the punctuation of the sentence around a URL."""
    url = url.rstrip(".,;:!?\"'>")
    return url[:-1] if url.endswith(")") and "(" not in url else url


def _file_path(text: str) -> str:
    """The path at the start of *text*, which may contain spaces.

    Takes the longest start that is an existing file, so words after the path are
    ignored. Without one, it is the first word, for the "not found" message."""
    import os
    import re
    if text.startswith("//"):       # file:///home/me/a.md
        text = text[2:]
    text = re.sub(r"^/(?=[A-Za-z]:[\\/])", "", text)    # file:///C:/me/a.md
    ends = [len(text)] + [m.start() for m in re.finditer(r"\s", text)][::-1]
    for end in ends:
        path = os.path.expanduser(text[:end].strip().strip("'\"").rstrip(",;"))
        for candidate in (path, path.rstrip(".!?'\"")):
            if os.path.isfile(candidate):
                return os.path.normpath(candidate)
    return os.path.expanduser(text.split()[0].strip("'\"").rstrip(",;"))


def _parse_knowledge_task(task: dict, action: str) -> dict:
    """
    Extract source_type and source_path from the task description.

    Supports:
      - "ingest url:https://..."
      - "ingest file:/absolute/path/to/doc.pdf"
      - "Add this to my knowledge base: https://..."  (URL auto-detected)
      - "Remember this: /path/to/file.txt"
    """
    import re
    description = task.get("description", "")

    # Explicit url: prefix
    m = re.search(r"\burl:\s*(https?://\S+)", description, re.IGNORECASE)
    if m:
        return {"source_type": "url", "source_path": _clean_url(m.group(1))}

    # Explicit file: prefix
    m = re.search(r"\bfile:\s*(\S.*)", description, re.IGNORECASE)
    if m:
        return {"source_type": "file", "source_path": _file_path(m.group(1))}

    # Auto-detect bare URL
    m = re.search(r"(https?://\S+)", description)
    if m:
        return {"source_type": "url", "source_path": _clean_url(m.group(1))}

    # Auto-detect file path (absolute, ~ or Windows drive)
    m = re.search(r"(?:^|(?<=[\s'\"]))((?:[~/]|[A-Za-z]:[\\/])[^\s,;]*.*\.\w+.*)", description)
    if m:
        return {"source_type": "file", "source_path": _file_path(m.group(1))}

    # Fallback: treat entire description as a text note to be stored as a temp file
    import os, tempfile, uuid
    from config import KNOWLEDGE_DIR
    note_path = os.path.join(KNOWLEDGE_DIR, f"note-{uuid.uuid4().hex[:8]}.txt")
    with open(note_path, "w", encoding="utf-8") as f:
        f.write(description)
    return {"source_type": "file", "source_path": note_path}


_register_phase6()


# ---------------------------------------------------------------------------
# Comparison harness — reference_agent + comparator
# ---------------------------------------------------------------------------

def _register_comparison_harness():
    from utils.result_types import ReferenceResult, ComparisonResult

    registry.register(AgentRegistration(
        name="reference_agent",
        output_type=ReferenceResult,
        status_label="reference_running",
        resolve_inputs=lambda task, outputs, db=None: {"task": task},
        is_failure=lambda result: False,
        research_eligible=False,
    ))

    registry.register(AgentRegistration(
        name="comparator",
        output_type=ComparisonResult,
        status_label="comparing",
        resolve_inputs=lambda task, outputs, db=None: {"task": task},
        is_failure=lambda result: False,
        research_eligible=False,
    ))


_register_comparison_harness()
