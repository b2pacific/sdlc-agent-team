from __future__ import annotations
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResearchNeeded(_Strict):
    query: str
    context: str = ""


class ResearchResult(_Strict):
    insights: list = Field(default_factory=list)
    sources: list = Field(default_factory=list)
    summary: str = ""


class ResearchObservation(_Strict):
    """A single tagged observation from the research investigator.

    tag values:
    - "verified"   : directly read from a source (file, URL, command output)
    - "inferred"   : logically deduced from one or more verified observations
    - "not_checked": relevant to the query but not yet verified
    """
    tag: Literal["verified", "inferred", "not_checked"]
    statement: str
    evidence: str = ""   # exact excerpt, command output, or file snippet
    source: str = ""     # file path, URL, or command string


class ResearchEvidenceBundle(_Strict):
    """Output of the ResearchInvestigatorAgent — input to ResearchSynthesizerAgent."""
    observations: list[ResearchObservation] = Field(default_factory=list)
    sources_visited: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    notes: str = ""


class SpecResult(_Strict):
    user_stories: list = Field(default_factory=list)
    acceptance_criteria: list = Field(default_factory=list)
    edge_cases: list = Field(default_factory=list)
    non_functional_requirements: list = Field(default_factory=list)
    raw: dict = Field(default_factory=dict)


class PlanResult(_Strict):
    steps: list = Field(default_factory=list)
    success: bool
    error: str = ""


class BuildResult(_Strict):
    success: bool
    completed_steps: list = Field(default_factory=list)
    error: str = ""
    failed_step: Optional[int] = None
    warnings: list[str] = Field(default_factory=list)


class Evidence(_Strict):
    """A single piece of evidence collected during a deep review.

    Findings cite evidence by `id`. The Synthesizer enforces that every
    critical/major finding has at least one `evidence_id` — that's what
    forces honesty about speculation vs. observation.
    """
    id: str
    type: str  # "file_read" | "command_output" | "diff" | "dep_compare" | "graph_query" | "pr_diff"
    source: str  # e.g. "app/app.go:35-50" or "go build ./..."
    content: str
    truncated: bool = False


class Finding(_Strict):
    severity: str  # "critical" | "major" | "minor" | "suggestion"
    category: str = "correctness"  # "correctness" | "security" | "regression" | "robustness" | "style"
    file: Optional[str] = None
    line: Optional[int] = None
    issue: str
    suggestion: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: str = "medium"  # "high" | "medium" | "low"


class CodeCitation(_Strict):
    """Structural link between an agent claim and the exact dependency source it read.

    Every finding that references third-party library behaviour must include at
    least one CodeCitation so the validator can cross-check version + content.
    """
    module: str                    # canonical module path as it appears in the lock file
    resolved_version: str          # exact version the resolver returned (incl. commit suffix)
    file: str                      # relpath inside the module source directory
    line_range: tuple[int, int]    # 1-indexed, inclusive [start, end]
    content_hash: str              # sha256 of excerpt text
    excerpt: str                   # the actual quoted text the agent reasons about

    @field_validator("file")
    @classmethod
    def _no_path_traversal(cls, v: str) -> str:
        if ".." in v.split("/") or v.startswith("/"):
            raise ValueError(f"CodeCitation.file must be a relative path: {v!r}")
        return v


class BinaryApiCitation(_Strict):
    """Citation for binary-only Java modules where source is unavailable.

    Uses javap-derived signatures instead of source lines.
    """
    module: str            # canonical maven coordinates, e.g. "com.example:lib:1.0"
    resolved_version: str
    class_name: str        # fully qualified class name
    method_signature: str  # e.g. "public void process(java.util.List)"
    signature_hash: str    # sha256 of the method signature string


class ComparisonRow(_Strict):
    field: str
    old_value: str = ""
    new_value: str = ""
    equivalent: bool = False
    evidence_id: Optional[str] = None
    note: str = ""


class ComparisonTable(_Strict):
    title: str
    rows: list[ComparisonRow] = Field(default_factory=list)


class ReviewResult(_Strict):
    """Output of any reviewer agent.

    Phase 0 reviewer emits `verdict`, `summary`, `findings` (flat dicts) only —
    the new fields below have safe defaults so existing call sites keep
    working unchanged. The deep-review pipeline populates everything.
    """
    verdict: str  # "approved" | "changes_requested" | "commented" | "blocked"
    summary: str
    findings: list = Field(default_factory=list)  # list[Finding] or legacy list[dict]
    review_type: str = "general"  # "behavioral_equivalence" | "correctness" | "security" | "general"
    scope: dict = Field(default_factory=dict)
    evidence: list[Evidence] = Field(default_factory=list)
    comparison_tables: list[ComparisonTable] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)
    suggested_followups: list[str] = Field(default_factory=list)
    citations: list[CodeCitation] = Field(default_factory=list)
    binary_citations: list[BinaryApiCitation] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Deep-review intermediate artifacts
# ---------------------------------------------------------------------------

class ReviewPlanStep(_Strict):
    """A single evidence-gathering action for the Evidence Collector to execute.

    Mirrors the shape of builder plan steps but the actions are read-only:
    no file mutation, no network writes. Type drives which tool the
    collector invokes.
    """
    id: str  # "step-1"
    type: str  # "read_file" | "run_command" | "fetch_pr_diff" | "dep_compare" | "graph_query"
    inputs: dict = Field(default_factory=dict)
    rationale: str = ""  # why this evidence is needed
    expected_evidence_type: str = "file_read"


class ReviewPlan(_Strict):
    review_type: str  # "behavioral_equivalence" | "correctness" | "security" | "general"
    scope: dict = Field(default_factory=dict)  # repos, files, libs, topics covered
    steps: list[ReviewPlanStep] = Field(default_factory=list)
    questions_to_answer: list[str] = Field(default_factory=list)
    summary: str = ""


class EvidenceBundle(_Strict):
    """Output of the Evidence Collector — the input to the Synthesizer."""
    evidence: list[Evidence] = Field(default_factory=list)
    failed_steps: list[dict] = Field(default_factory=list)  # [{step_id, error}]
    notes: str = ""
    # Fields populated by the merged reactive collector (replaces ReviewPlanner output)
    review_type: str = "general"
    scope: dict = Field(default_factory=dict)
    questions_to_answer: list[str] = Field(default_factory=list)


class TestDesignResult(_Strict):
    """Output of the TestDesigner agent — phases 1-4 of the legacy QA flow.

    Lists test cases without generating or running test code. Consumed by
    the QA agent (which adds execution + coverage) or returned directly to
    the user via the `test_design` pipeline.
    """
    code_analysis: dict = Field(default_factory=dict)
    test_cases: list = Field(default_factory=list)
    summary: str = ""
    citations: list[CodeCitation] = Field(default_factory=list)
    binary_citations: list[BinaryApiCitation] = Field(default_factory=list)


class QAResult(_Strict):
    overall_status: str  # "passed" | "failed"
    test_strategy: str
    summary: str
    results: list = Field(default_factory=list)
    test_cases: list = Field(default_factory=list)
    code_analysis: dict = Field(default_factory=dict)
    assertion_review: dict = Field(default_factory=dict)
    chunk_results: list = Field(default_factory=list)
    coverage: dict = Field(default_factory=dict)
    citations: list[CodeCitation] = Field(default_factory=list)
    binary_citations: list[BinaryApiCitation] = Field(default_factory=list)


class DebugResult(_Strict):
    patch_plan: list = Field(default_factory=list)
    success: bool
    error: str = ""
    citations: list[CodeCitation] = Field(default_factory=list)
    binary_citations: list[BinaryApiCitation] = Field(default_factory=list)


class VerificationResult(_Strict):
    """Output of the Verifier stage (gap 5).

    Traceability: maps each acceptance criterion to the test/code that satisfies
    it. Independent oracle: records property/golden tests the verifier generated
    and ran to break the LLM-checks-LLM circularity.

    verdict is ``verified`` iff no criterion is ``unmet`` and no executed oracle
    failed; otherwise ``unmet`` (which the ``verifier_unmet`` predicate routes
    back to coding, then escalates on exhaustion).
    """
    verdict: str = "verified"          # "verified" | "unmet"
    criteria: list = Field(default_factory=list)   # [{criterion,status,evidence,reason}]
    oracles: list = Field(default_factory=list)     # [{criterion,feasible,executed,passed,run_command,skip_reason,output}]
    unmet_criteria: list = Field(default_factory=list)
    summary: str = ""
    citations: list[CodeCitation] = Field(default_factory=list)


class CodingResult(_Strict):
    success: bool
    summary: str = ""
    completed_steps: list[str] = Field(default_factory=list)
    error: str = ""
    warnings: list[str] = Field(default_factory=list)
    citations: list[CodeCitation] = Field(default_factory=list)


class LocatedRepo(_Strict):
    name: str = ""
    path: str = ""
    source: str = ""  # local | cache | github


class SubTaskSpec(_Strict):
    sub_id: str                                    # short suffix, e.g. "1" or "auth-api"
    description: str
    depends_on: list[str] = Field(default_factory=list)  # sibling sub_ids
    pipeline_hint: str = ""                          # e.g. "full_sdlc", "research_deep"


class DecompositionResult(_Strict):
    """Output of the decomposer stage (Workstream E).

    Describes how one task was split into a dependency DAG of sub-tasks. The
    decomposer materialises them as real DB tasks and records their ids in
    ``spawned_task_ids``; empty means the task itself does the work.
    """
    should_decompose: bool = False
    needs_build: bool = False                        # the task then joins and checks code
    subtasks: list[SubTaskSpec] = Field(default_factory=list)
    aggregation: Optional[str] = None                # description of the assembly task
    aggregation_pipeline_hint: str = "research_quick"
    summary: str = ""
    spawned_task_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ContextBundle(_Strict):
    """Output of the context_scout pre-flight stage (Workstream D).

    A best-effort snapshot of what the team gathered about a task's domain
    before committing to a pipeline: which repos back it, the files/docs worth
    reading, and any genuinely human-owned questions that remain. Always
    returned (empty on failure) so the scout stage never blocks the pipeline.
    """
    summary: str = ""
    located_repos: list[LocatedRepo] = Field(default_factory=list)
    key_files: list[str] = Field(default_factory=list)
    external_docs: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    workspace_path: Optional[str] = None
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Pipeline / Router models
# ---------------------------------------------------------------------------

class PipelineStage(_Strict):
    agent: str
    on_failure: Optional[str] = None       # Stage to jump to when this stage fails
    on_success_loop: Optional[str] = None  # Legacy (removed debugger loop); ignored, kept so pipelines saved by older versions still load
    max_retries: int = 0
    trigger_on_failure_only: bool = False  # If True, skip this stage unless reached via an on_failure jump
    skip_if: Optional[str] = None          # Name of a predicate in orchestrator.skip_predicates.SKIP_PREDICATES; if it returns True, this stage is skipped
    # Per-stage override of the agent registry's `is_failure`. The registry's
    # `is_failure` answers the agent-level question "did the agent fail to do
    # its job" (malformed/missing result). Whether a *well-formed* result
    # should trigger this stage's `on_failure` jump is a pipeline-policy
    # question that varies by template — e.g. a reviewer verdict of
    # `changes_requested` is a retry trigger in `full_sdlc` but the terminal
    # output in `review_only`. Set this to a predicate name from
    # `orchestrator.failure_predicates.FAILURE_PREDICATES` to override.
    failure_predicate: Optional[str] = None
    # Stage outputs to keep in ctx.stage_outputs when this stage's on_failure
    # jump fires. Normally reset_for_jump wipes every stage between the jump
    # target and the failing stage. List agent names here to exempt them so
    # their results survive the retry (e.g. preserve test_designer output when
    # qa fails and jumps back to coding).
    # The stages named here are also not run again on the way back, so only list
    # ones whose output doesn't depend on the code that was just changed.
    preserve_outputs: list[str] = Field(default_factory=list)
    # Advisory stage: its failure_predicate may trigger a bounded repair loop
    # (via on_failure), but on retry exhaustion the pipeline PROCEEDS to the
    # next stage instead of escalating — i.e. it can never terminally block. Use
    # for subjective gates (the reviewer) that sit in front of objective gates
    # (QA + verifier), which are the only stages allowed to fail a task.
    advisory: bool = False


class PipelineDefinition(_Strict):
    pipeline_type: str
    stages: list[PipelineStage]
    terminal_status: str = "completed"
    requires: list[str] = Field(default_factory=list)  # resource tags this pipeline can satisfy


class RouterResult(_Strict):
    pipeline_type: str
    reasoning: str = ""


# ---------------------------------------------------------------------------
# Memory models
# ---------------------------------------------------------------------------

class MemoryEntry(_Strict):
    memory_type: str          # "semantic" | "episodic"
    category: str             # "pattern" | "preference" | "decision" | "error" | "event"
    content: str
    tags: list[str] = Field(default_factory=list)
    source_task_id: str = ""
    relevance_score: float = 0.0
    memory_id: Optional[int] = None


class MemoryStoreResult(_Strict):
    stored_count: int
    memories: list[MemoryEntry] = Field(default_factory=list)


class MemoryQueryResult(_Strict):
    memories: list[MemoryEntry] = Field(default_factory=list)
    summary: str = ""


# ---------------------------------------------------------------------------
# Reflection model
# ---------------------------------------------------------------------------

class ReflectionResult(_Strict):
    patterns_detected: list[str] = Field(default_factory=list)
    improvement_suggestions: list[str] = Field(default_factory=list)
    failure_analysis: list[dict] = Field(default_factory=list)
    summary: str = ""


# ---------------------------------------------------------------------------
# Scheduler model
# ---------------------------------------------------------------------------

class ScheduleResult(_Strict):
    schedule_id: str
    action: str              # "created" | "updated" | "deleted" | "triggered"
    next_run_at: str = ""
    message: str = ""


# ---------------------------------------------------------------------------
# Productivity model (Phase 3)
# ---------------------------------------------------------------------------

class ProductivityResult(_Strict):
    actions_taken: list = Field(default_factory=list)  # [{action, detail, status}]
    summary: str = ""
    data: dict = Field(default_factory=dict)           # emails found, events listed, etc.


# ---------------------------------------------------------------------------
# Content model (Phase 4)
# ---------------------------------------------------------------------------

class ContentResult(_Strict):
    platform: str = ""         # "twitter" | "linkedin" | "medium" | "draft"
    content_type: str = ""     # "tweet" | "post" | "article"
    content: str = ""          # the actual text
    published_url: str = ""    # URL if published, empty if draft
    draft_path: str = ""       # file path if saved as draft
    summary: str = ""


# ---------------------------------------------------------------------------
# Phase 6 — Synthesis, Knowledge, Monitor models
# ---------------------------------------------------------------------------

class BriefingSection(_Strict):
    heading: str
    items: list[str] = Field(default_factory=list)


class BriefingResult(_Strict):
    sections: list[BriefingSection] = Field(default_factory=list)
    priorities: list[str] = Field(default_factory=list)  # top 3-5 actions
    summary: str = ""
    briefing_id: str = ""


class KnowledgeIngestResult(_Strict):
    doc_id: str = ""
    title: str = ""
    chunks_count: int = 0
    success: bool = True
    error: str = ""


class KnowledgeQueryResult(_Strict):
    answer: str = ""
    sources: list[str] = Field(default_factory=list)   # doc titles / URLs
    chunks: list[str] = Field(default_factory=list)    # raw retrieved chunks


class MonitorAlert(_Strict):
    alert_id: str
    monitor_name: str
    content: str
    severity: str = "info"   # "info" | "warning" | "critical"
    fired_at: str = ""


class MonitorCheckResult(_Strict):
    checked_count: int = 0
    alerts_fired: int = 0
    alerts: list[MonitorAlert] = Field(default_factory=list)
    monitor_id: str = ""        # set when a monitor was registered
    summary: str = ""


# ---------------------------------------------------------------------------
# Comparison harness models
# ---------------------------------------------------------------------------

class ReferenceResult(_Strict):
    """Output of the reference agent — independent single-shot baseline."""
    task_id: str = ""
    pipeline_type: str = ""
    findings: list[str] = Field(default_factory=list)
    verdict: str = ""
    evidence_notes: list[str] = Field(default_factory=list)
    unverified: list[str] = Field(default_factory=list)
    summary: str = ""


class ComparisonResult(_Strict):
    """Output of the comparator agent — diff between team and reference."""
    task_id: str = ""
    pipeline_type: str = ""
    shared_findings: list[str] = Field(default_factory=list)
    team_only: list[str] = Field(default_factory=list)
    reference_only: list[str] = Field(default_factory=list)   # team gaps — most valuable
    quality_score: float = 0.0                                 # 0–1: fraction of reference covered
    coverage_notes: str = ""
    improvement_suggestions: list[str] = Field(default_factory=list)
    team_summary: str = ""
    reference_summary: str = ""


class DeliveryResult(_Strict):
    """Output of the deliver stage (Phase 3).

    status: "delivered" (pushed + draft PR open), "skipped" (not requested, or
    no GitHub remote), "ci_failed" (routed back to coding), or "error" (push /
    PR creation failed; needs a human, never retried by coding).
    ci_status: "passed" | "failed" | "none" (no CI configured) | "timeout" |
    "n/a" (nothing was pushed).
    """
    status: str = "skipped"
    branch: str = ""
    remote_repo: str = ""
    pr_url: str = ""
    pr_number: int = 0
    ci_status: str = "n/a"
    ci_failures: list = Field(default_factory=list)   # [{name, link, log_tail}]
    summary: str = ""
    error: str = ""
    warnings: list = Field(default_factory=list)
