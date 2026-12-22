from __future__ import annotations
import logging
import re
from config import (
    ROUTER_MODEL, MAX_REPLAN_ATTEMPTS, MAX_DEBUG_ATTEMPTS, VERIFIER_MAX_RETRIES,
    DELIVERY_MAX_CI_FIXES,
    CONTEXT_SCOUT_ENABLED, DECOMPOSITION_ENABLED, MAX_DECOMPOSITION_DEPTH,
)
from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.result_types import PipelineStage, PipelineDefinition


class PipelineMismatch(Exception):
    """Raised when no registered pipeline can satisfy the task's required resources."""

    def __init__(self, pipeline_type: str, missing: set, needed: set, provided: set):
        self.pipeline_type = pipeline_type
        self.missing = missing
        self.needed = needed
        self.provided = provided
        super().__init__(
            f"Router proposed '{pipeline_type}' but task needs {sorted(missing)} "
            f"which that pipeline does not provide. "
            f"Needed: {sorted(needed)}, provided: {sorted(provided)}."
        )

logger = logging.getLogger(__name__)

AGENT_ROLES = {
    "pm": "Generates product specs (user stories, acceptance criteria, edge cases) from task descriptions",
    "coding": "Fully autonomous coding agent: explores workspace, plans, writes code, runs tests, fixes failures — all in one loop",
    "reviewer": "Reviews built code for correctness, security, and quality (single-shot, light-touch)",
    "evidence_collector": "Reactive investigator: reasons and collects evidence in one loop, emits an EvidenceBundle for the Synthesizer",
    "review_synthesizer": "Produces an evidence-cited ReviewResult with comparison tables",
    "test_designer": "Designs structured test cases (lists scenarios, no execution)",
    "qa": "Generates and runs test suites against built code",
    "research": "Answers quick knowledge queries with insights, sources, and summaries (single-shot, cached)",
    "research_investigator": "Stage 1 of research_deep: reactive tool-using investigator — tags every observation as verified/inferred/not_checked; no deliverable pressure",
    "research_synthesizer": "Stage 2 of research_deep: structures verified/inferred observations from the investigator into a clean ResearchResult; no tool access",
    "reference_agent": "Independent single-shot baseline: backward-reasoning agent that independently solves the same task as the team pipeline — used for comparison",
    "comparator": "Diffs team pipeline output vs reference agent output, producing a quality score and improvement suggestions",
    "decomposer": "Splits one large task into a dependency DAG of sub-tasks (+ optional aggregation) that run via normal dispatch",
}

# ---------------------------------------------------------------------------
# Pipeline templates
# ---------------------------------------------------------------------------

def _deliver_stage() -> PipelineStage:
    """Phase 3: push + draft PR + CI watch. Opt-in per task (skip_if); a CI
    failure goes back to coding (no workspace wipe), bounded by
    DELIVERY_MAX_CI_FIXES."""
    return PipelineStage(
        agent="deliver",
        skip_if="delivery_not_requested",
        failure_predicate="delivery_ci_failed",
        on_failure="coding",
        max_retries=DELIVERY_MAX_CI_FIXES,
        preserve_outputs=["test_designer"],
    )


PIPELINE_TEMPLATES: dict[str, PipelineDefinition] = {
    "full_sdlc": PipelineDefinition(
        pipeline_type="full_sdlc",
        stages=[
            PipelineStage(agent="pm"),
            PipelineStage(
                agent="coding", on_failure="coding", max_retries=MAX_REPLAN_ATTEMPTS,
            ),
            PipelineStage(
                agent="reviewer", on_failure="coding", max_retries=MAX_REPLAN_ATTEMPTS,
                failure_predicate="reviewer_verdict_not_approved",
                # Advisory: critical/major findings trigger up to MAX_REPLAN_ATTEMPTS
                # coding repair loops, but the reviewer cannot terminally block —
                # on exhaustion the pipeline proceeds to the objective QA + verifier
                # gates, which decide the terminal status.
                advisory=True,
            ),
            PipelineStage(
                agent="test_designer",
                skip_if="qa_unnecessary_for_docs_only",
                on_failure="test_designer",
                max_retries=MAX_REPLAN_ATTEMPTS,
            ),
            PipelineStage(
                agent="qa",
                skip_if="qa_unnecessary_for_docs_only",
                failure_predicate="qa_overall_status_not_passed",
                on_failure="coding",
                max_retries=MAX_DEBUG_ATTEMPTS,
                preserve_outputs=["test_designer"],
            ),
            PipelineStage(
                agent="verifier",
                skip_if="qa_unnecessary_for_docs_only",
                failure_predicate="verifier_unmet",
                on_failure="coding",
                max_retries=VERIFIER_MAX_RETRIES,
                preserve_outputs=["test_designer"],   # QA re-tests the fix
            ),
            _deliver_stage(),
        ],
        terminal_status="qa_passed",
        requires=["external_read", "workspace_read", "workspace_write", "shell_exec"],
    ),
    "research_quick": PipelineDefinition(
        # Single-stage, FAST model, result cached. Use for simple factual /
        # explanatory queries ("explain X", "what is Y", "summarise Z").
        pipeline_type="research_quick",
        stages=[PipelineStage(agent="research")],
        terminal_status="completed",
        requires=["external_read"],
    ),
    "research_deep": PipelineDefinition(
        # Two-stage genuine investigation: investigator collects tagged
        # evidence with tool access; synthesizer structures only what was
        # verified. Use for gap analyses, before/after comparisons,
        # multi-file code investigations, and any query where hallucinating
        # an "answer" would be worse than acknowledging a gap.
        # Result is NOT cached — each run is a fresh investigation.
        pipeline_type="research_deep",
        stages=[
            PipelineStage(agent="research_investigator"),
            PipelineStage(
                agent="research_synthesizer",
                # Don't ship an empty deep result as completed — fail loudly.
                failure_predicate="research_result_empty",
            ),
        ],
        terminal_status="completed",
        requires=["external_read"],
    ),
    "spec_only": PipelineDefinition(
        pipeline_type="spec_only",
        stages=[PipelineStage(agent="pm")],
        terminal_status="completed",
        requires=["external_read"],
    ),
    "review_only": PipelineDefinition(
        pipeline_type="review_only",
        stages=[PipelineStage(agent="reviewer")],
        terminal_status="completed",
        requires=["workspace_read"],
    ),
    "review_deep": PipelineDefinition(
        # Multi-stage review for non-trivial PRs / behavioral-equivalence
        # checks / library upgrades. The Evidence Collector reasons and
        # collects in one reactive loop; Synthesizer produces a
        # ReviewResult where every blocking finding cites evidence.
        pipeline_type="review_deep",
        stages=[
            PipelineStage(agent="evidence_collector"),
            PipelineStage(agent="review_synthesizer"),
        ],
        terminal_status="completed",
        # external_read for PR fetch + upstream docs; workspace_read so the
        # reviewer can actually open the target repo; shell_exec for
        # `go build`/`go test`/`grep`/etc. through run_workspace_command.
        requires=["external_read", "workspace_read", "shell_exec"],
    ),
    "qa_only": PipelineDefinition(
        pipeline_type="qa_only",
        stages=[
            PipelineStage(
                agent="test_designer",
                on_failure="test_designer",
                max_retries=MAX_REPLAN_ATTEMPTS,
            ),
            PipelineStage(agent="qa"),
        ],
        terminal_status="completed",
        requires=["workspace_read", "shell_exec"],
    ),
    "test_design": PipelineDefinition(
        # Lists test cases for existing code without running anything.
        # Use when the user asks "give me test cases for X" — designer
        # produces a structured TestDesignResult and the pipeline ends.
        pipeline_type="test_design",
        stages=[
            PipelineStage(
                agent="test_designer",
                on_failure="test_designer",
                max_retries=MAX_REPLAN_ATTEMPTS,
            ),
        ],
        terminal_status="completed",
        requires=["workspace_read"],
    ),
    "plan_and_build": PipelineDefinition(
        pipeline_type="plan_and_build",
        stages=[
            PipelineStage(
                agent="coding", on_failure="coding", max_retries=MAX_REPLAN_ATTEMPTS,
            ),
        ],
        terminal_status="completed",
        requires=["external_read", "workspace_read", "workspace_write", "shell_exec"],
    ),
    "build_and_test": PipelineDefinition(
        pipeline_type="build_and_test",
        stages=[
            PipelineStage(
                agent="coding", on_failure="coding", max_retries=MAX_REPLAN_ATTEMPTS,
            ),
            PipelineStage(
                agent="test_designer",
                skip_if="qa_unnecessary_for_docs_only",
                on_failure="test_designer",
                max_retries=MAX_REPLAN_ATTEMPTS,
            ),
            PipelineStage(
                agent="qa",
                skip_if="qa_unnecessary_for_docs_only",
                failure_predicate="qa_overall_status_not_passed",
                on_failure="coding",
                max_retries=MAX_DEBUG_ATTEMPTS,
                preserve_outputs=["test_designer"],
            ),
            PipelineStage(
                agent="verifier",
                skip_if="qa_unnecessary_for_docs_only",
                failure_predicate="verifier_unmet",
                on_failure="coding",
                max_retries=VERIFIER_MAX_RETRIES,
                preserve_outputs=["test_designer"],   # QA re-tests the fix
            ),
            _deliver_stage(),
        ],
        terminal_status="qa_passed",
        requires=["external_read", "workspace_read", "workspace_write", "shell_exec"],
    ),
    # Phase 3 — Productivity
    "productivity": PipelineDefinition(
        pipeline_type="productivity",
        stages=[PipelineStage(agent="productivity")],
        terminal_status="completed",
        requires=["external_read", "gmail", "calendar"],
    ),
    # Phase 4 — Content Creator
    "content_create": PipelineDefinition(
        pipeline_type="content_create",
        stages=[PipelineStage(agent="content")],
        terminal_status="completed",
        requires=["external_read", "social_post"],
    ),
    # Phase 5 — Curation / Research with feeds
    "curate": PipelineDefinition(
        pipeline_type="curate",
        stages=[PipelineStage(agent="research")],
        terminal_status="completed",
        requires=["external_read"],
    ),
    # Phase 6 — Synthesis (Daily Briefing)
    "briefing": PipelineDefinition(
        pipeline_type="briefing",
        stages=[PipelineStage(agent="synthesis")],
        terminal_status="completed",
        requires=["internal_state_read", "gmail", "calendar"],
    ),
    # Phase 6 — Knowledge Base (Second Brain)
    "knowledge_ingest": PipelineDefinition(
        pipeline_type="knowledge_ingest",
        stages=[PipelineStage(agent="knowledge_ingest")],
        terminal_status="completed",
        requires=["external_read", "workspace_read", "knowledge_rw"],  # local files too
    ),
    "knowledge_query": PipelineDefinition(
        pipeline_type="knowledge_query",
        stages=[PipelineStage(agent="knowledge_query")],
        terminal_status="completed",
        requires=["external_read", "knowledge_rw"],
    ),
    "monitor": PipelineDefinition(
        pipeline_type="monitor",
        stages=[PipelineStage(agent="monitor")],
        terminal_status="completed",
        requires=["external_read", "internal_state_read"],
    ),
    # Comparison harness — spawned automatically when compare=true on a task
    "reference_agent": PipelineDefinition(
        pipeline_type="reference_agent",
        stages=[PipelineStage(agent="reference_agent")],
        terminal_status="completed",
        requires=["external_read"],
    ),
    "comparator": PipelineDefinition(
        pipeline_type="comparator",
        stages=[PipelineStage(agent="comparator")],
        terminal_status="completed",
        requires=["external_read"],
    ),
}

# Context-acquisition pre-flight (Workstream D). When enabled, prepend a
# `context_scout` stage to the code/investigation pipelines so the team gathers
# the repos/files/docs it needs — and may set workspace_path — before starting.
# Opt-in via CONTEXT_SCOUT_ENABLED; off by default so existing routing is
# unchanged until the stage is proven.
# Auto task-decomposition (Workstream E). The `decompose` template only EXISTS
# when enabled — so when disabled it can't be routed to (an unknown type from the
# LLM falls back to the default; an explicit hint only pins known templates), and
# no scattered guards are needed. A depth backstop in route_task prevents a
# sub-task from re-entering decomposition.
if DECOMPOSITION_ENABLED:
    PIPELINE_TEMPLATES["decompose"] = PipelineDefinition(
        pipeline_type="decompose",
        stages=[PipelineStage(agent="decomposer")],
        terminal_status="completed",
        requires=["external_read"],
    )

_CONTEXT_SCOUT_PIPELINES = ("full_sdlc", "build_and_test", "plan_and_build", "review_deep")
if CONTEXT_SCOUT_ENABLED:
    _scout_stage = PipelineStage(agent="context_scout")
    for _name in _CONTEXT_SCOUT_PIPELINES:
        _defn = PIPELINE_TEMPLATES.get(_name)
        if _defn is None or (_defn.stages and _defn.stages[0].agent == "context_scout"):
            continue
        PIPELINE_TEMPLATES[_name] = _defn.model_copy(
            update={"stages": [_scout_stage, *_defn.stages]}
        )

DEFAULT_TEMPLATE = "full_sdlc"

# Derived from all registered templates so new templates automatically participate
# in deps_satisfied without requiring a manual update to utils/task_status.
# Failure statuses are added explicitly since no template declares them as terminal.
SUCCESS_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {t.terminal_status for t in PIPELINE_TEMPLATES.values()}
)
TERMINAL_STATUSES: frozenset[str] = frozenset(
    SUCCESS_TERMINAL_STATUSES | {"failed", "qa_exhausted"}
)


def register_pipeline(pipeline: PipelineDefinition):
    """Allow external modules to add pipeline templates at startup."""
    PIPELINE_TEMPLATES[pipeline.pipeline_type] = pipeline

# ---------------------------------------------------------------------------
# Router LLM prompt
# ---------------------------------------------------------------------------

ROUTER_SYSTEM_PROMPT = """You are a task router for a multi-agent automation system.
Given a task description, classify it into the most appropriate pipeline type AND
list the resource capabilities the task requires.

Available pipeline types:
- full_sdlc: Full software development lifecycle (spec -> plan -> build -> review -> test -> verify). Use when requirements are vague, high-level or open-ended and need a spec first, or for larger multi-component projects where a formal code review pays off.
- research_quick: Simple factual / explanatory queries — explain, summarise, answer a question, tell me about X. Single-shot, FAST model, result cached. Use when the answer is likely in training data or a single web source. This also covers codebase questions whose sole deliverable is a short markdown summary and where hallucinating a gap would be obvious.
- research_deep: Deep investigation where accuracy matters more than speed. Two-stage pipeline: investigator uses tools to collect tagged evidence, synthesizer structures only what was verified. Use for: gap analyses, before/after comparisons, "does X have tests?", multi-file / multi-repo investigations, dependency audits, or any query where an unsupported assumption would be harmful. The synthesizer will explicitly acknowledge gaps rather than fill them with plausible-sounding text.
- spec_only: Generate a product specification only. Use when the task explicitly asks for requirements, user stories, or a spec document without building anything.
- review_only: Light review of existing code or a small PR. Use for quick single-shot reviews where the user wants a verdict, not an investigation. Skip this in favour of `review_deep` if the task description signals deep validation intent (see below).
- review_deep: Multi-stage evidence-gathering review (plan → collect → synthesize). Use when the task description contains words like "validate", "behavioral equivalence", "no logical change", "exhaustive", "field-by-field", "byte-level", "prove safe", "library upgrade", "dependency bump", "config schema migration", or when the task explicitly points at a local repo path AND asks for non-trivial verification. Also use when the user has previously pushed back on a `review_only` outcome.
- test_design: List test cases for existing code WITHOUT running them. Use when the task asks for "test cases", "test scenarios", "test plan", "list of tests to write", or any analysis-of-tests-needed without execution. The output is a structured list of cases (name, target, scenario, priority, expected outcome).
- qa_only: Write and RUN tests for existing code. Use when the task asks to test, validate, execute, or run test cases against code that already exists. If the user only wants the LIST of test cases (no running), use test_design instead.
- plan_and_build: Plan and build code without review or testing. Use ONLY when the user explicitly asks for a quick prototype or throwaway script and wants no tests.
- build_and_test: Build, test and verify code without a separate spec or review step. The DEFAULT for well-specified coding tasks and bug fixes: when the description already states the requirements precisely (file/function names, signatures, behaviours, edge cases, errors to raise), a PM spec adds nothing and only costs time.
- productivity: Manage email and calendar. Use when the task involves reading, sending, or drafting emails; checking, creating, updating, or deleting calendar events; or asking about today's schedule.
- content_create: Draft or publish content (tweets, LinkedIn posts, blog posts, articles). Use when the task involves writing, drafting, or publishing social media content or blog posts.
- curate: Fetch and summarise content from RSS feeds, YouTube, or URLs. Use for content curation, daily digests, or summarising multiple sources.
- briefing: Generate a synthesised personal daily briefing. Use when the user asks for a summary of their day, morning briefing, status overview, or "what should I focus on".
- monitor: Set up ongoing watching of a GitHub repo or issue, an RSS feed or a web page, with an alert when it changes. Use when the user says "monitor X", "watch X for", "alert me when", "let me know if X changes". For a one-time summary use curate; to write monitoring software use a build pipeline.
- knowledge_ingest: Add a document, note, URL, or file to the personal knowledge base. Use when the user says "remember this", "add this to my notes", "ingest this document", "save this URL", or wants to store information for later retrieval.
- knowledge_query: Search or query the personal knowledge base. Use when the user asks "what do I know about X", "search my notes", "recall...", or wants to retrieve previously ingested information.

Known resource tags (use these exact strings in the `requires` list):
- external_read: task needs to fetch URLs, GitHub issues/PRs, RSS feeds, or web content
- workspace_read: task needs to read files in the local workspace
- workspace_write: task needs to create or modify files in the local workspace
- shell_exec: task needs to run shell commands or execute tests
- gmail: task involves reading or sending email
- calendar: task involves reading or managing calendar events
- social_post: task involves publishing to social media or a blog
- internal_state_read: task needs to read internal state (task history, memories, alerts)
- knowledge_rw: task involves the personal knowledge base

Classification rules (read carefully):
- INTENT decides the pipeline, not surface phrasing. If the task asks you to CHANGE
  CODE — fix, implement, add, create, write, refactor, patch a file/module/function,
  add or make tests pass — the deliverable is working code, so choose a BUILD pipeline
  (full_sdlc / build_and_test / plan_and_build). A task framed as "the module X has a
  bug ... fix it and add tests" is a BUILD task, not research, even though it opens with
  an explanation.
- research_quick / research_deep are for READ-ONLY, explanatory deliverables only
  (explain, compare, summarise, answer a question). Never route an imperative
  code-modification task to a research pipeline.
- Derive `requires` from the task's actual DELIVERABLE, not from the pipeline you
  picked. If the deliverable is changed code, `requires` MUST include workspace_write
  and shell_exec — even if you are unsure which build pipeline fits.

Return STRICT JSON only — no markdown, no code fences, no extra text.

Schema:
{"pipeline_type": "<type>", "requires": ["<resource_tag>", ...], "reasoning": "<one sentence explanation>"}
"""


# Honor an explicit "Pipeline: <name>" or "Pipeline type: <name>" hint so the
# user can pin routing without relying on the LLM. Tolerates spacing and
# underscore variants ("pipeline:", "pipeline type:", "pipeline_type =",
# "Pipeline-Type:"). Only short-circuits when <name> is a real template —
# unknown names fall through to the LLM as before. The known-template check
# is the false-positive guard: a casual "build a pipeline: <something>" only
# pins if <something> happens to be a template name.
_PIPELINE_HINT_RE = re.compile(r"(?i)pipeline(?:[\s_-]*type)?\s*[:=]\s*([A-Za-z_][\w-]*)")


def _explicit_pipeline_hint(description: str) -> str | None:
    m = _PIPELINE_HINT_RE.search(description or "")
    if not m:
        return None
    name = m.group(1).strip().lower()
    return name if name in PIPELINE_TEMPLATES else None


def _parse_router_response(content: str) -> tuple[str, list[str], str]:
    """Parse and validate a router LLM response. Returns (pipeline_type, requires, reasoning)."""
    result = parse_llm_json(content, source="router")
    pipeline_type = result.get("pipeline_type", DEFAULT_TEMPLATE)
    requires = result.get("requires") or []
    reasoning = result.get("reasoning", "")
    if pipeline_type not in PIPELINE_TEMPLATES:
        logger.warning(
            f"Router returned unknown pipeline type '{pipeline_type}', "
            f"falling back to {DEFAULT_TEMPLATE}"
        )
        pipeline_type = DEFAULT_TEMPLATE
    return pipeline_type, requires, reasoning


def _eligible_pipelines(needed: set[str]) -> list[str]:
    """Return pipeline names whose `requires` is a superset of *needed*."""
    return [
        name for name, defn in PIPELINE_TEMPLATES.items()
        if needed.issubset(set(defn.requires))
    ]


# ---------------------------------------------------------------------------
# Keyword router — deterministic fallback and LLM hint
# ---------------------------------------------------------------------------

# Ordered rules: first match wins. More-specific patterns appear before
# general ones. When nothing matches, falls back to research_quick (cheap)
# rather than full_sdlc (expensive).
_KEYWORD_RULES: list[tuple[tuple[str, ...], str]] = [
    # Productivity / communication
    (("email", "gmail", "calendar", "schedule meeting", "check my calendar",
      "inbox", "send mail", "read mail", "unread mail", "draft mail",
      "book a meeting", "create event"), "productivity"),
    # Content creation
    (("tweet", "twitter", "linkedin", "blog post", "publish post",
      "social media post", "draft post", "write a post"), "content_create"),
    # Daily briefing
    (("morning briefing", "daily briefing", "my day", "what should i focus",
      "status overview", "give me my briefing"), "briefing"),
    # Knowledge ingest
    (("remember this", "add to my notes", "add to my knowledge",
      "add this to my knowledge base", "ingest this", "save this url",
      "store this document", "add this document"), "knowledge_ingest"),
    # Knowledge query
    (("what do i know about", "search my notes", "search my knowledge",
      "recall what", "what have i learned", "query my knowledge"), "knowledge_query"),
    # Deep review (before light review — more specific)
    (("validate behavioral", "behavioral equivalence", "no logical change",
      "exhaustive review", "field-by-field", "prove safe", "library upgrade",
      "dependency bump", "config schema migration", "byte-level"), "review_deep"),
    # Light review
    (("review this", "code review", "review the code", "pr review",
      "pull request review", "check this code", "lgtm"), "review_only"),
    # Test design (listing, no execution — before qa_only)
    (("list test cases", "test cases for", "test scenarios", "test plan",
      "list of tests", "tests to write", "what tests should"), "test_design"),
    # QA — run tests
    (("run tests", "execute tests", "test this code", "run test suite",
      "test suite", "qa check", "run qa", "write and run tests"), "qa_only"),
    # Spec / requirements only
    (("write a spec", "product spec", "user stories", "acceptance criteria",
      "requirements document", "product requirements", "write a prd",
      "spec only"), "spec_only"),
    # Build + test (no review — before full_sdlc)
    (("build and test", "implement and test", "code and test",
      "build with tests"), "build_and_test"),
    # Quick prototype
    (("prototype", "quick script", "throwaway script", "proof of concept",
      "poc", "quick build", "just build"), "plan_and_build"),
    # Full SDLC — code-building keywords
    (("implement", "create a", "build a", "develop a", "write a function",
      "write a class", "write a script", "add a feature", "add feature",
      "fix the bug", "fix bug", "refactor", "add support for",
      "new feature", "new endpoint", "new api"), "full_sdlc"),
    # Ongoing watching (after the build rules: "build a service to monitor the ...")
    (("monitor the", "alert me when", "alert me if", "notify me when",
      "notify me if", "watch the"), "monitor"),
    # Deep research — investigation that must not hallucinate gaps
    (("gap analysis", "find all gaps", "before and after", "does it have tests",
      "does x have tests", "coverage analysis", "dependency audit",
      "multi-repo", "across multiple repos", "investigate whether",
      "analyze the codebase", "analyse the codebase",
      "do not modify any files", "analysis only"), "research_deep"),
    # Quick research / information — broad catch-all before the default
    (("research", "explain", "summarize", "summarise", "what is",
      "how does", "tell me about", "describe", "give me an overview",
      "history of", "compare", "difference between", "pros and cons"), "research_quick"),
]

# Decomposition keyword rule + router-prompt clause are added ONLY when enabled,
# so keyword_router never references a template that doesn't exist. Prepended so
# a genuinely multi-part request is split before it matches full_sdlc.
if DECOMPOSITION_ENABLED:
    _KEYWORD_RULES.insert(0, (
        ("break this into", "break it into", "decompose", "split into subtasks",
         "split this into", "multiple services", "several services", "end to end",
         "end-to-end", "multi-part", "multi-step project", "across services"),
        "decompose",
    ))
    ROUTER_SYSTEM_PROMPT += (
        "\n- decompose: Split a large, multi-part task into a dependency graph of "
        "sub-tasks that each fit a single pipeline. Use ONLY when the task clearly "
        "contains multiple separable pieces of work (e.g. changes across several "
        "services that then need integrating). Requires: external_read."
    )


def keyword_router(description: str) -> PipelineDefinition:
    """Deterministic pipeline selection based on keyword matching.

    Used as (a) a hint passed to the LLM router prompt and (b) the fallback
    when the LLM call fails. Intentionally conservative: descriptions that
    match no keyword return ``research_quick`` (cheap) rather than ``full_sdlc``
    (expensive).
    """
    lower = description.lower()
    for keywords, pipeline_type in _KEYWORD_RULES:
        if any(kw in lower for kw in keywords):
            return PIPELINE_TEMPLATES[pipeline_type]
    return PIPELINE_TEMPLATES["research_quick"]


def _gate_decompose(defn: PipelineDefinition, task: dict) -> PipelineDefinition:
    """Recursion backstop: never let a task at/over the depth cap re-enter
    decomposition — collapse it to full_sdlc so sub-tasks actually get built."""
    if defn.pipeline_type != "decompose":
        return defn
    depth = 0
    meta = task.get("metadata_json")
    if isinstance(meta, dict):
        try:
            depth = int(meta.get("depth", 0) or 0)
        except (TypeError, ValueError):
            depth = 0
    if depth >= MAX_DECOMPOSITION_DEPTH:
        logger.info(
            f"Task depth {depth} >= {MAX_DECOMPOSITION_DEPTH} — not decomposing; "
            f"routing to full_sdlc instead"
        )
        return PIPELINE_TEMPLATES["full_sdlc"]
    return defn


# Imperative code-modification verbs. Their presence *with* a code object means
# the deliverable is changed code, which needs a workspace + shell regardless of
# which pipeline the router LLM picks for itself.
_CODE_INTENT_VERBS = (
    "implement", "build ", "create ", "write ", "add ", "fix ", "refactor",
    "patch", "rewrite", "extend the", "modify", "debug", "make it pass",
    "make the test", "get the test",
)
# Objects that mark the work as code (not prose/spec/research). Kept tight to
# avoid substring false positives (e.g. "function" matches "non-functional
# requirements" in a spec) — the coding cases all hit .py / module / pytest.
# Extensions must end there: docs.python.org, feed.rss and google.com aren't code.
_CODE_FILE_RE = re.compile(r"\.(?:py|jsx?|tsx?|go|java|rb|rs)\b")
_CODE_OBJECTS = (
    "module", "class ",
    "script", "unit test", "pytest", "test suite", "the code", "codebase",
    "the bug", "failing test",
)


def _derive_required_resources(description: str) -> set:
    """Independently infer resource tags from the task's DELIVERABLE, decoupled
    from whichever pipeline the router LLM chose for itself.

    This is the independent check that lets the existing capability cross-check
    catch a misroute: a "fix flatten.py + add tests" task needs a workspace and
    shell, which a research pipeline can't provide — so the mismatch fires and
    the router is forced onto an eligible build pipeline. Verb+object intent, not
    a pipeline-name keyword list; conservative so genuine read-only questions
    ("how does X work", "explain", "compare") never trigger it.
    """
    d = description.lower()
    has_build_verb = any(v in d for v in _CODE_INTENT_VERBS)
    has_code_object = bool(_CODE_FILE_RE.search(d)) or any(o in d for o in _CODE_OBJECTS)
    if has_build_verb and has_code_object:
        return {"workspace_read", "workspace_write", "shell_exec"}
    return set()


_VERIFICATION_ASK_RE = re.compile(
    r"\b(?:tests?|tested|testing|pytest|acceptance criteria|must|raises?|edge cases?)\b"
)
# "no tests needed", "without any unit tests", "don't write tests", "skip the tests"
_NO_TESTS_RE = re.compile(
    r"\b(?:no|without|skip|don'?t|do not|doesn'?t|does not|not)\s+"
    r"(?:(?:need|want|require|write|add|include|bother|with|any|the|unit|to|be)\s+)*"
    r"(?:tests?|tested|testing)\b"
)


def _enforce_verification(defn: PipelineDefinition, description: str) -> PipelineDefinition:
    """Never skip verification when the task asks for it.

    plan_and_build has no QA and no verifier. Benchmarking showed the router
    choosing it for a precisely specified task that asked for tests; it passed,
    but only by luck. A task that mentions tests or states requirements gets
    build_and_test instead.
    """
    if defn.pipeline_type != "plan_and_build":
        return defn
    d = _NO_TESTS_RE.sub(" ", description.lower().replace("\u2019", "'"))
    if _VERIFICATION_ASK_RE.search(d):
        logger.info("Verification guard: task asks for tests/requirements — "
                    "upgrading 'plan_and_build' to 'build_and_test'")
        return PIPELINE_TEMPLATES["build_and_test"]
    return defn


def _enforce_code_intent(defn: PipelineDefinition, description: str) -> PipelineDefinition:
    """Path-independent guard: if the deliverable is changed code but the chosen
    pipeline can't satisfy workspace_write/shell_exec, upgrade to a build pipeline.

    The LLM-path capability cross-check only runs when the router LLM succeeds;
    when it fails and we fall back to keyword_router (or the LLM under-declares),
    this guard still prevents a code task from silently landing on research. Same
    independent verb+object intent signal, applied to every non-pinned route.
    """
    needed = _derive_required_resources(description)
    if not needed or needed <= set(defn.requires):
        return defn
    target = PIPELINE_TEMPLATES["build_and_test"]
    logger.info(
        f"Code-intent guard: '{defn.pipeline_type}' cannot satisfy "
        f"{sorted(needed - set(defn.requires))} — upgrading to '{target.pipeline_type}'"
    )
    return target


def route_task(task: dict, model: str = None) -> PipelineDefinition:
    description = task.get("description", "")
    use_model = model or ROUTER_MODEL

    pinned = _explicit_pipeline_hint(description)
    if pinned:
        # Still enforce capability requirements for explicit hints so a
        # misconfigured task description fails fast with a clear error.
        defn = PIPELINE_TEMPLATES[pinned]
        logger.info(f"Routed task '{description[:80]}' -> {pinned} (explicit hint)")
        return _gate_decompose(defn, task)

    keyword_suggestion = keyword_router(description)

    try:
        raw = call_llm(
            [
                {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Task: {description}\n\n"
                        f"Keyword analysis suggests: {keyword_suggestion.pipeline_type}. "
                        f"Agree or override with reasoning."
                    ),
                },
            ],
            model=use_model,
            agent="router",
        )
        pipeline_type, requires, reasoning = _parse_router_response(raw)
        # Union the LLM's self-declared requires with an INDEPENDENT derivation
        # from the deliverable, so the LLM can't hide a misroute by under-
        # declaring requirements consistent with its wrong pick.
        needed = set(requires) | _derive_required_resources(description)
        provided = set(PIPELINE_TEMPLATES[pipeline_type].requires)
        missing = needed - provided

        if missing:
            # First pick can't satisfy the task — retry with eligible list.
            eligible = _eligible_pipelines(needed)
            if eligible:
                eligible_desc = ", ".join(sorted(eligible))
                retry_raw = call_llm(
                    [
                        {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": (
                                f"Task: {description}\n\n"
                                f"Your previous suggestion '{pipeline_type}' cannot satisfy "
                                f"the required resources {sorted(missing)}. "
                                f"You MUST choose from this list of eligible pipelines "
                                f"that cover all required resources: {eligible_desc}."
                            ),
                        },
                    ],
                    model=use_model,
                    agent="router",
                )
                pipeline_type, requires, reasoning = _parse_router_response(retry_raw)
                provided = set(PIPELINE_TEMPLATES[pipeline_type].requires)
                missing = set(requires) - provided

            if missing:
                raise PipelineMismatch(pipeline_type, missing, needed, provided)

        logger.info(f"Routed task '{description[:80]}' -> {pipeline_type} ({reasoning})")
        chosen = _enforce_code_intent(PIPELINE_TEMPLATES[pipeline_type], description)
        chosen = _enforce_verification(chosen, description)
        return _gate_decompose(chosen, task)

    except PipelineMismatch:
        raise
    except Exception as e:
        from utils import usage_pause
        if usage_pause.is_paused():
            # Don't persist a keyword-fallback route chosen only because the
            # LLM is unavailable; the task is re-queued and routed after reset.
            raise
        fallback = keyword_router(description)
        logger.error(
            f"Router LLM failed, falling back to keyword_router "
            f"({fallback.pipeline_type}): {e}"
        )
        fallback = _enforce_code_intent(fallback, description)
        fallback = _enforce_verification(fallback, description)
        return _gate_decompose(fallback, task)
