import os
from dotenv import load_dotenv

load_dotenv()  # load variables from .env file in project root into os.environ

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

TASKS_DIR = os.path.join(BASE_DIR, "tasks")
OUTPUTS_DIR = os.path.join(BASE_DIR, "outputs")
WORKSPACE_DIR = os.path.join(BASE_DIR, "workspace")

TASK_PICKUP_INTERVAL = 5
MAX_REPLAN_ATTEMPTS = 3
MAX_DEBUG_ATTEMPTS = 2
# Verifier (gap 5): times an "unmet acceptance criteria" verdict loops back to
# coding before the executor escalates for human input (WS4).
VERIFIER_MAX_RETRIES = int(os.getenv("VERIFIER_MAX_RETRIES", "2"))
QA_COMMAND_TIMEOUT = int(os.getenv("QA_COMMAND_TIMEOUT", "120"))  # seconds per test/command step

# Per-stage wall-clock budget (seconds). A stage exceeding this is failed into
# the normal retry/escalation path (StageTimeoutError → RETRY_ONCE_THEN_ABORT)
# rather than hanging the worker thread. Must exceed a stage's worst-case
# max_retries × per-call hard timeout. 0 disables the cap.
STAGE_WALLCLOCK_BUDGET_SEC = int(os.getenv("STAGE_WALLCLOCK_BUDGET_SEC", "900"))
# Longer-running stages (multi-LLM-call + subprocess work) get a bigger budget.
STAGE_WALLCLOCK_BUDGET_OVERRIDES = {
    "coding": int(os.getenv("STAGE_BUDGET_CODING", "1800")),
    "qa": int(os.getenv("STAGE_BUDGET_QA", "1800")),
    "evidence_collector": int(os.getenv("STAGE_BUDGET_EVIDENCE", "1800")),
}
CLONE_TIMEOUT = int(os.getenv("CLONE_TIMEOUT", "600"))  # seconds for git clone operations
RETRY_ALERT_THRESHOLD = 3
WORKER_THREADS = 4

# Autonomy governor (Workstream A): per-task USD ceiling. When the accumulated
# LLM spend for a single task (utils.llm_client.get_task_cost) reaches this, the
# pipeline stops before the next stage and escalates for human approval instead
# of overspending silently. Only enforceable on backends that report per-call
# cost (the Claude Code SDK path does; the raw OpenAI path reports 0 cost, where
# the A1 tool-turn cap is the bound instead). Set to 0 to disable.
TASK_COST_CEILING_USD = float(os.getenv("TASK_COST_CEILING_USD", "2.00"))

DB_PATH = os.path.join(BASE_DIR, "tasks.db")
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "8"))
DB_POOL_ACQUIRE_TIMEOUT = float(os.getenv("DB_POOL_ACQUIRE_TIMEOUT", "30.0"))

# Seconds a task may stay in an in-progress status before the orphan sweep
# resets it. Default 30 min — generous enough for long builder/QA runs.
TASK_STALE_TIMEOUT = int(os.getenv("TASK_STALE_TIMEOUT", "1800"))

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")

# Two-tier model selection. SMART_MODEL is used by reasoning/judgment agents
# (PM, Planner, Reviewer, Debugger, TestDesigner, Synthesis, Reflection, Chat).
# FAST_MODEL is used by mechanical/structured agents (Router, QA, Content,
# Productivity, Memory, Knowledge, Monitor, Research). See utils/model_router.py
# for the per-agent assignment.
SMART_MODEL = os.environ.get("SMART_MODEL", os.environ.get("MODEL", "gpt-5.4-mini"))
FAST_MODEL  = os.environ.get("FAST_MODEL",  "gpt-5.4-mini")

# Deprecated alias — kept so existing .env and code referencing MODEL keep working.
MODEL = SMART_MODEL

ROUTER_MODEL = os.environ.get("ROUTER_MODEL", FAST_MODEL)

# Per-agent escape hatch. Keys are agent names from utils/model_router.AGENT_TIERS;
# values are model name strings that override the tier-based default.
AGENT_MODEL_OVERRIDES: dict[str, str] = {}
CLAUDE_CODE_AGENT_MODEL_OVERRIDES: dict[str, str] = {
    # Half the price of Opus 5.6, and in eval/bug_catch it caught the same bugs. It keeps
    # the smart tier's effort: that is what was tested (eval/bench/RESULTS.md, 2026-12-24).
    "verifier": os.getenv("CLAUDE_CODE_VERIFIER_MODEL", "claude-sonnet-5-6"),
}

# Claude Code subprocess backend (alternative to OpenAI API)
USE_CLAUDE_CODE            = os.getenv("USE_CLAUDE_CODE", "true").lower() == "true"
CLAUDE_CODE_SMART_MODEL    = os.getenv("CLAUDE_CODE_SMART_MODEL", os.getenv("CLAUDE_CODE_MODEL", "claude-sonnet-5-6"))
CLAUDE_CODE_FAST_MODEL     = os.getenv("CLAUDE_CODE_FAST_MODEL",  "claude-haiku-5-5")
# Deprecated alias — kept so existing .env keeps working.
CLAUDE_CODE_MODEL          = CLAUDE_CODE_SMART_MODEL

# ---------------------------------------------------------------------------
# Per-tier limits (SMART = reasoning agents, FAST = mechanical agents)
# ---------------------------------------------------------------------------
# Max assistant turns per call.
CLAUDE_CODE_SMART_MAX_TURNS     = int(os.getenv("CLAUDE_CODE_SMART_MAX_TURNS",    "30"))
CLAUDE_CODE_FAST_MAX_TURNS      = int(os.getenv("CLAUDE_CODE_FAST_MAX_TURNS",     "10"))
# Per-call USD ceiling enforced by the SDK CLI (--max-budget-usd).
CLAUDE_CODE_SMART_MAX_BUDGET_USD = float(os.getenv("CLAUDE_CODE_SMART_MAX_BUDGET_USD", "2.00"))
CLAUDE_CODE_FAST_MAX_BUDGET_USD  = float(os.getenv("CLAUDE_CODE_FAST_MAX_BUDGET_USD",  "0.25"))
# Effort level passed to the SDK.
CLAUDE_CODE_SMART_EFFORT        = os.getenv("CLAUDE_CODE_SMART_EFFORT", "low")
CLAUDE_CODE_FAST_EFFORT         = os.getenv("CLAUDE_CODE_FAST_EFFORT",  "low")

# Autonomy governor (Workstream A): tool-call turn cap for the raw OpenAI
# `run_with_tools` loop. The Claude Code SDK path enforces its own max_turns
# (CLAUDE_CODE_*_MAX_TURNS); this mirrors that bound for the OpenAI fallback,
# whose loop was previously unbounded (`while True`). On cap-hit the loop drops
# tools and forces one final answer from the context already gathered.
MAX_TOOL_TURNS_SMART = int(os.getenv("MAX_TOOL_TURNS_SMART", str(CLAUDE_CODE_SMART_MAX_TURNS)))
MAX_TOOL_TURNS_FAST  = int(os.getenv("MAX_TOOL_TURNS_FAST",  str(CLAUDE_CODE_FAST_MAX_TURNS)))

# ---------------------------------------------------------------------------
# Public web search (Workstream B) — lets agents DISCOVER URLs, not just fetch
# ones they already know. Provider is pluggable; the default is the keyless
# DuckDuckGo HTML endpoint so no API key is required to get started.
# ---------------------------------------------------------------------------
WEB_SEARCH_PROVIDER = os.getenv("WEB_SEARCH_PROVIDER", "duckduckgo")
WEB_SEARCH_MAX_RESULTS = int(os.getenv("WEB_SEARCH_MAX_RESULTS", "5"))

# ---------------------------------------------------------------------------
# Repo discovery (Workstream C) — let agents FIND a service's code on their own.
# DEV_ROOTS are scanned by locate_repo; a repo not found locally is cloned from
# GITHUB_ORG into REPO_CACHE_DIR by clone_if_missing. DEV_ROOTS also form the
# allowlist for write_local_file (plus WORKSPACE_DIR, REPO_CACHE_DIR, the system
# temp dir, and LOCAL_WRITE_EXTRA_ROOTS) so autonomous writes can't escape known
# roots into ~/.ssh, /etc, credential stores, etc.
# ---------------------------------------------------------------------------
DEV_ROOTS = [
    os.path.realpath(os.path.expanduser(p.strip()))
    for p in os.getenv(
        "DEV_ROOTS", "~/Documents,~/code,~/go/src,~/workspace,~/projects"
    ).split(",")
    if p.strip()
]
REPO_CACHE_DIR = os.path.realpath(os.path.expanduser(
    os.getenv("REPO_CACHE_DIR", os.path.join(WORKSPACE_DIR, "_repo_cache"))
))
# Optional extra roots that write_local_file is permitted to write into.
LOCAL_WRITE_EXTRA_ROOTS = [
    os.path.realpath(os.path.expanduser(p.strip()))
    for p in os.getenv("LOCAL_WRITE_EXTRA_ROOTS", "").split(",")
    if p.strip()
]

# Tasks that change an existing repository work in their own clone of it, under
# workspace/_checkouts, and the result comes back as a branch (utils/checkout.py).
# false = work directly in the repository; then run one task at a time per repository.
ISOLATED_CHECKOUTS = (os.getenv("ISOLATED_CHECKOUTS") or "true").lower() == "true"
# Run the linters, formatters and type checkers a repository uses on what a task changed
# (utils/repo_checks.py). New problems go to the coding agent this many times; what is left
# is listed in the pull request and doesn't fail the task.
REPO_CHECKS = (os.getenv("REPO_CHECKS") or "true").lower() == "true"
REPO_CHECK_FIX_ROUNDS = int(os.getenv("REPO_CHECK_FIX_ROUNDS") or "2")
REPO_CHECK_TIMEOUT_SEC = int(os.getenv("REPO_CHECK_TIMEOUT_SEC") or "180")
# Delete a finished task's clone (once its work is in your repository) and installed
# packages nobody used after this many days (utils/cleanup.py). 0 = never.
CLEANUP_AFTER_DAYS = int(os.getenv("CLEANUP_AFTER_DAYS") or "7")

# ---------------------------------------------------------------------------
# Context-acquisition pre-flight stage (Workstream D). When enabled, a
# `context_scout` stage runs first on code/investigation pipelines: it gathers
# the repos/files/docs a task needs (local -> GitHub -> web) before the pipeline
# commits, and sets workspace_path when it confidently locates the target repo.
# Opt-in — leave off until the governor + discovery tools are proven on real tasks.
# ---------------------------------------------------------------------------
CONTEXT_SCOUT_ENABLED = os.getenv("CONTEXT_SCOUT_ENABLED", "false").lower() == "true"
CONTEXT_SCOUT_MAX_TURNS = int(os.getenv("CONTEXT_SCOUT_MAX_TURNS", "12"))

# ---------------------------------------------------------------------------
# Auto task-decomposition (Workstream E). When enabled, a `decompose` pipeline
# becomes selectable: the decomposer splits one large task into a dependency DAG
# of sub-tasks (+ an optional final aggregation task) that the orchestrator runs
# via the normal dependency-gated dispatch. Opt-in and depth/fan-out bounded so
# it cannot recurse or fan out without limit.
# ---------------------------------------------------------------------------
DECOMPOSITION_ENABLED = os.getenv("DECOMPOSITION_ENABLED", "false").lower() == "true"
MAX_DECOMPOSITION_DEPTH = int(os.getenv("MAX_DECOMPOSITION_DEPTH", "2"))
MAX_SUBTASKS = int(os.getenv("MAX_SUBTASKS", "8"))

# ---------------------------------------------------------------------------
# Timeout config (applies to every SDK call regardless of tier)
# ---------------------------------------------------------------------------
# Hard per-call wall-clock cap (seconds). The stream is forcibly aborted when
# this expires so no thread can hang forever.
CLAUDE_CODE_HARD_TIMEOUT_SEC    = int(os.getenv("CLAUDE_CODE_HARD_TIMEOUT_SEC", "600"))
# Test design's code inventory for non-Python files. Optional input, so it gets
# far less time than a normal call.
CODE_ANALYSIS_TIMEOUT_SEC       = int(os.getenv("CODE_ANALYSIS_TIMEOUT_SEC", "120"))
# Unchanged files sent to test design and the verifier next to the changed ones,
# as context (characters). Changed files are always sent.
RELATED_CONTEXT_MAX_CHARS       = int(os.getenv("RELATED_CONTEXT_MAX_CHARS", "60000"))
# Idle per-call cap (seconds). If the SDK goes silent (no new message) for
# this long the stream is aborted — catches subprocess stalls mid-turn.
# Raised from 180s to 300s after legitimate mid-stream stalls during
# test_designer / reviewer runs on large repos (e.g. iam-proxy). The 600s
# hard timeout still bounds the call.
CLAUDE_CODE_IDLE_TIMEOUT_SEC    = int(os.getenv("CLAUDE_CODE_IDLE_TIMEOUT_SEC",  "300"))
# Pre-stream cap (seconds). Time-to-first-message can exceed the idle window
# on large prompts because the model is still ingesting; once any message
# arrives we switch to the tighter idle deadline.
CLAUDE_CODE_FIRST_MESSAGE_TIMEOUT_SEC = int(os.getenv("CLAUDE_CODE_FIRST_MESSAGE_TIMEOUT_SEC", "60"))
# Longer idle timeout for the CodingAgent — complex tasks need more think-time between tool calls.
# Aligned with CLAUDE_CODE_IDLE_TIMEOUT_SEC (300s) after a large-repo analysis task tripped the 180s
# window mid-think; the 600s hard timeout still bounds the call.
CLAUDE_CODE_CODING_IDLE_TIMEOUT_SEC   = int(os.getenv("CLAUDE_CODE_CODING_IDLE_TIMEOUT_SEC",  "300"))
# Idle timeout for the QA tool-use loop — the agent runs commands and iterates.
CLAUDE_CODE_QA_LOOP_IDLE_TIMEOUT_SEC = int(os.getenv("CLAUDE_CODE_QA_LOOP_IDLE_TIMEOUT_SEC", "240"))
# ---------------------------------------------------------------------------
# Deprecated single-name aliases — if explicitly set in env they override
# BOTH tiers so existing .env files keep working without surprise.
# New deployments should use the per-tier vars above.
# ---------------------------------------------------------------------------
_legacy_max_tool_iters  = os.environ.get("CLAUDE_CODE_MAX_TOOL_ITERS",  None)
_legacy_max_budget_usd  = os.environ.get("CLAUDE_CODE_MAX_BUDGET_USD",  None)
_legacy_effort          = os.environ.get("CLAUDE_CODE_EFFORT",          None)

if _legacy_max_tool_iters is not None:
    CLAUDE_CODE_SMART_MAX_TURNS      = int(_legacy_max_tool_iters)
    CLAUDE_CODE_FAST_MAX_TURNS       = int(_legacy_max_tool_iters)
if _legacy_max_budget_usd is not None:
    CLAUDE_CODE_SMART_MAX_BUDGET_USD = float(_legacy_max_budget_usd)
    CLAUDE_CODE_FAST_MAX_BUDGET_USD  = float(_legacy_max_budget_usd)
if _legacy_effort is not None:
    CLAUDE_CODE_SMART_EFFORT         = _legacy_effort
    CLAUDE_CODE_FAST_EFFORT          = _legacy_effort

# Keep the old single-name names so any existing import of them still resolves
# to a sensible value (fast-tier defaults as a conservative pick).
CLAUDE_CODE_MAX_TOOL_ITERS = CLAUDE_CODE_FAST_MAX_TURNS
CLAUDE_CODE_MAX_BUDGET_USD = CLAUDE_CODE_FAST_MAX_BUDGET_USD
CLAUDE_CODE_EFFORT         = CLAUDE_CODE_FAST_EFFORT

# ---------------------------------------------------------------------------
# Per-agent overrides for the evidence_collector
# Deep dependency reviews require more budget and turns than the shared smart
# tier provides. These override the smart-tier defaults for this agent only.
# ---------------------------------------------------------------------------
CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_BUDGET_USD = float(
    os.getenv("CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_BUDGET_USD", "5.00")
)
CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_TURNS = int(
    os.getenv("CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_TURNS", "50")
)
CLAUDE_CODE_EVIDENCE_COLLECTOR_EFFORT = os.getenv(
    "CLAUDE_CODE_EVIDENCE_COLLECTOR_EFFORT", "high"
)

# ---------------------------------------------------------------------------
# Per-agent overrides for the research agent (research_deep pipeline)
# Defaults match the FAST tier so research_quick behavior is unchanged;
# research_deep bumps these via opts_override at call time.
# ---------------------------------------------------------------------------
CLAUDE_CODE_RESEARCH_MAX_TURNS = int(
    os.getenv("CLAUDE_CODE_RESEARCH_MAX_TURNS", str(CLAUDE_CODE_FAST_MAX_TURNS))
)
CLAUDE_CODE_RESEARCH_MAX_BUDGET_USD = float(
    os.getenv("CLAUDE_CODE_RESEARCH_MAX_BUDGET_USD", str(CLAUDE_CODE_FAST_MAX_BUDGET_USD))
)

# ---------------------------------------------------------------------------
# Per-agent overrides for the research investigator (research_deep stage 1)
# Mirrors the evidence_collector overrides — deep code investigations need
# the same budget/turn headroom as deep dependency reviews.
# ---------------------------------------------------------------------------
CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_BUDGET_USD = float(
    os.getenv("CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_BUDGET_USD", "5.00")
)
CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_TURNS = int(
    os.getenv("CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_TURNS", "50")
)
CLAUDE_CODE_RESEARCH_INVESTIGATOR_EFFORT = os.getenv(
    "CLAUDE_CODE_RESEARCH_INVESTIGATOR_EFFORT", "high"
)

# ---------------------------------------------------------------------------
# Unknown-env-var warner.
# Warn at import time about any CLAUDE_CODE_* env var this module does not
# read. Catches silent typos like CLAUDE_CODE_MAX_TOOL_CALLS (correct name
# is CLAUDE_CODE_MAX_TOOL_ITERS) — those would otherwise sit in .env doing
# nothing for months. Uses warnings.warn rather than logger because logging
# may not be configured yet at config-import time.
# ---------------------------------------------------------------------------
_KNOWN_CLAUDE_CODE_VARS = frozenset({
    "USE_CLAUDE_CODE",
    "CLAUDE_CODE_MODEL",  # deprecated alias, still read
    "CLAUDE_CODE_SMART_MODEL",
    "CLAUDE_CODE_VERIFIER_MODEL",
    "CLAUDE_CODE_FAST_MODEL",
    "CLAUDE_CODE_SMART_MAX_TURNS",
    "CLAUDE_CODE_FAST_MAX_TURNS",
    "CLAUDE_CODE_SMART_MAX_BUDGET_USD",
    "CLAUDE_CODE_FAST_MAX_BUDGET_USD",
    "CLAUDE_CODE_SMART_EFFORT",
    "CLAUDE_CODE_FAST_EFFORT",
    "CLAUDE_CODE_HARD_TIMEOUT_SEC",
    "CLAUDE_CODE_IDLE_TIMEOUT_SEC",
    "CLAUDE_CODE_FIRST_MESSAGE_TIMEOUT_SEC",
    "CLAUDE_CODE_CODING_IDLE_TIMEOUT_SEC",
    "CLAUDE_CODE_QA_LOOP_IDLE_TIMEOUT_SEC",
    # Deprecated single-name vars — still honored
    "CLAUDE_CODE_MAX_TOOL_ITERS",
    "CLAUDE_CODE_MAX_BUDGET_USD",
    "CLAUDE_CODE_EFFORT",
    # Per-agent overrides
    "CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_BUDGET_USD",
    "CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_TURNS",
    "CLAUDE_CODE_EVIDENCE_COLLECTOR_EFFORT",
    "CLAUDE_CODE_RESEARCH_MAX_TURNS",
    "CLAUDE_CODE_RESEARCH_MAX_BUDGET_USD",
    "CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_BUDGET_USD",
    "CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_TURNS",
    "CLAUDE_CODE_RESEARCH_INVESTIGATOR_EFFORT",
    # Injected by the Claude Code CLI when running under `claude` — not
    # consumed by this app, but harmless. Listed here to suppress false
    # positives when developers run the system from inside a Claude Code
    # session.
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SESSION_ID",
})

import warnings as _warnings
_unknown_cc_vars = sorted(
    k for k in os.environ
    if k.startswith("CLAUDE_CODE_") and k not in _KNOWN_CLAUDE_CODE_VARS
)
if _unknown_cc_vars:
    _warnings.warn(
        f"Unknown CLAUDE_CODE_* env vars (typo? unimplemented?): "
        f"{_unknown_cc_vars}. These are being ignored. "
        f"See .env.example for the supported list.",
        stacklevel=2,
    )

# GitHub credentials (injected into git/gh subprocess calls by the builder)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_ORG = os.environ.get("GITHUB_ORG", "")
GITHUB_USERNAME = os.environ.get("GITHUB_USERNAME", "")
GIT_AUTHOR_NAME = os.environ.get("GIT_AUTHOR_NAME", "AI Agent")
GIT_AUTHOR_EMAIL = os.environ.get("GIT_AUTHOR_EMAIL", "agent@localhost")

# Whose identity drives shell git/gh subprocess calls (commit, push, clone).
#   "bot"  — inject GITHUB_TOKEN, override ~/.gitconfig, force GIT_AUTHOR_*.
#   "user" — leave the parent env, ~/.gitconfig, SSH agent, and gh auth alone.
# HTTP tool calls in utils/tool_runner.py keep using GITHUB_TOKEN regardless.
GIT_IDENTITY = os.environ.get("GIT_IDENTITY", "bot").strip().lower()

# Memory Agent
MEMORY_MAX_QUERY_RESULTS = 10
MEMORY_SUCCESS_BOOST = 0.1
MEMORY_FAILURE_DECAY = -0.05
MEMORY_DECAY_LAMBDA = 0.01
MEMORY_QUERY_FETCH_MULTIPLIER = 3
# Minimum effective relevance score for a memory to be injected into agent context.
# Memories whose effective_score (relevance × temporal decay) falls below this
# threshold are silently dropped at the DB query layer.
MEMORY_MIN_RELEVANCE = float(os.getenv("MEMORY_MIN_RELEVANCE", "0.5"))

# Memory recall (utils/memory_recall.py) — how many past learnings to inject
# into core-agent prompts (PM, coding, test_designer), and the minimum
# relevance_score a memory must have to be recalled at input-resolution time.
MEMORY_RECALL_TOP_K = int(os.getenv("MEMORY_RECALL_TOP_K", "5"))
MEMORY_RECALL_MIN_SCORE = float(os.getenv("MEMORY_RECALL_MIN_SCORE", "0.0"))

# Self-monitoring (agents/self_monitor) — the team watches its own vital signs
# and fires monitor_alerts on degradation, reusing the monitor_alerts table +
# WebSocket push. All self-alerts hang off one reserved monitor row.
SELF_MONITOR_ID = "__self__"
SELF_MONITOR_INTERVAL = int(os.getenv("SELF_MONITOR_INTERVAL", "600"))   # seconds between sweeps
SELF_MONITOR_WINDOW = int(os.getenv("SELF_MONITOR_WINDOW", "20"))        # recent terminal tasks scored
SELF_MONITOR_MIN_SAMPLE = int(os.getenv("SELF_MONITOR_MIN_SAMPLE", "5")) # don't alert below this many samples
SELF_MONITOR_MIN_SUCCESS_RATE = float(os.getenv("SELF_MONITOR_MIN_SUCCESS_RATE", "0.6"))
SELF_MONITOR_STUCK_THRESHOLD = int(os.getenv("SELF_MONITOR_STUCK_THRESHOLD", "3"))
SELF_MONITOR_ESCALATION_THRESHOLD = int(os.getenv("SELF_MONITOR_ESCALATION_THRESHOLD", "3"))

# Reflection Agent
REFLECTION_INTERVAL = 5
REFLECTION_HISTORY_DEPTH = 20

# Workspace Snapshots
WORKSPACE_SNAPSHOT_ENABLED = True

# Audit Loop
AUDIT_ANALYSIS_INTERVAL = 5
AUDIT_RULE_APPROVAL_THRESHOLD = 0.8
AUDIT_MIN_TRIGGER_COUNT = 5

# Scheduler Agent
SCHEDULER_ENABLED = True
SCHEDULER_MAX_RECURRING = 50

# Chat server (Phase 1)
CHAT_HOST = os.getenv("CHAT_HOST", "127.0.0.1")
CHAT_PORT = int(os.getenv("CHAT_PORT", "8000"))
APPROVAL_TIMEOUT_SECONDS = int(os.getenv("APPROVAL_TIMEOUT_SECONDS", "600"))
# When an approval needs a human but nobody can answer (no chat UI connected),
# deny at once instead of blocking the stage for APPROVAL_TIMEOUT_SECONDS and
# then denying anyway.
APPROVAL_FAIL_FAST_UNATTENDED = (
    os.getenv("APPROVAL_FAIL_FAST_UNATTENDED") or "true"
).lower() == "true"
# Chat auth is always on. Set CHAT_SECRET to choose the secret; when empty a
# random one is generated once and stored in .chat_secret (see chat/auth.py).
CHAT_SECRET = os.getenv("CHAT_SECRET", "")
# Extra browser origins allowed to use the chat API/WebSocket, comma-separated
# (e.g. "https://agents.example.com" when hosted behind a domain). Same-origin
# requests from localhost / CHAT_HOST are always allowed.
CHAT_ALLOWED_ORIGINS = [
    o.strip().rstrip("/") for o in os.getenv("CHAT_ALLOWED_ORIGINS", "").split(",")
    if o.strip()
]

# ---------------------------------------------------------------------------
# Autonomy (Phase 2) — who answers the team's questions
# ---------------------------------------------------------------------------
# supervised  — every escalation / ask_user goes to a human (previous behaviour)
# autonomous  — a "tech lead" decider answers what a human doesn't own (an
#               implementation choice, a reasonable assumption) and the task
#               resumes; credentials, irreversible external actions, scope
#               changes and budget still go to a human, who is notified
# unattended  — as autonomous, and a question a human owns times out after
#               NEEDS_INPUT_TIMEOUT_HOURS into a failure report instead of
#               waiting forever
AUTONOMY_LEVEL = (os.getenv("AUTONOMY_LEVEL") or "autonomous").strip().lower()
# Escalations the decider may resolve for one task before a human is required
# (bounds decide → resume → fail → decide loops).
MAX_AUTONOMOUS_DECISIONS = int(os.getenv("MAX_AUTONOMOUS_DECISIONS") or "3")
NEEDS_INPUT_TIMEOUT_HOURS = float(os.getenv("NEEDS_INPUT_TIMEOUT_HOURS") or "24")
# When the LLM account hits its usage limit and the message has no parseable
# reset time, pause all agent work for this many minutes.
USAGE_LIMIT_FALLBACK_PAUSE_MIN = int(os.getenv("USAGE_LIMIT_FALLBACK_PAUSE_MIN") or "30")
# macOS desktop notification when a task needs a human (in addition to the chat UI).
NOTIFY_DESKTOP = (os.getenv("NOTIFY_DESKTOP") or "true").lower() == "true"
# Shown as the notification title so you can tell who is notifying you
# (macOS labels osascript notifications with "Script Editor" regardless).
NOTIFY_SENDER_NAME = os.getenv("NOTIFY_SENDER_NAME") or "SDLC Agent Team"

# ---------------------------------------------------------------------------
# Delivery (Phase 3) — push the agent branch, open a DRAFT PR, watch CI
# ---------------------------------------------------------------------------
# Opt-in per task ("deliver": true in the task JSON, or a "Deliver: pr" line in
# the description), because pushing and opening a PR are externally visible.
# DELIVERY_DEFAULT=true delivers every code task whose workspace has a GitHub
# remote. Hard rules in code: draft only, never merge, never force-push, never
# push the default branch.
DELIVERY_DEFAULT = (os.getenv("DELIVERY_DEFAULT") or "false").lower() == "true"
DELIVERY_CI_TIMEOUT_SEC = int(os.getenv("DELIVERY_CI_TIMEOUT_SEC") or "1200")
DELIVERY_CI_POLL_SEC = int(os.getenv("DELIVERY_CI_POLL_SEC") or "20")
# If no CI check has appeared on the PR after this long, assume the repo has no CI.
DELIVERY_NO_CI_GRACE_SEC = int(os.getenv("DELIVERY_NO_CI_GRACE_SEC") or "90")
# CI failures sent back to the coding agent before giving up.
DELIVERY_MAX_CI_FIXES = int(os.getenv("DELIVERY_MAX_CI_FIXES") or "2")
# Delivery refuses to push commits that seem to hold a password or key
# (utils/secret_scan.py). Ids of findings you checked and want to let through:
SECRET_SCAN_ALLOW = os.getenv("SECRET_SCAN_ALLOW") or ""
# Opt-in: watch the open PRs of delivered tasks. Comments by people with write access
# and merge conflicts send the task back to coding; the fix goes to the same PR.
PR_FOLLOWUP_ENABLED = (os.getenv("PR_FOLLOWUP_ENABLED") or "false").lower() == "true"
PR_FOLLOWUP_INTERVAL = int(os.getenv("PR_FOLLOWUP_INTERVAL") or "300")
# Rounds per PR. Each one may spend up to TASK_COST_CEILING_USD.
PR_FOLLOWUP_MAX_ROUNDS = int(os.getenv("PR_FOLLOWUP_MAX_ROUNDS") or "5")
# Wait until nobody has commented for this long, so a series of comments is one round.
PR_FOLLOWUP_QUIET_SEC = int(os.getenv("PR_FOLLOWUP_QUIET_SEC") or "120")
# People whose comments count without write access, per repository. Needed where you can't
# push: GitHub doesn't tell you there who has write access.
# "owner/repo: alice bob; owner/other: carol"
PR_FOLLOWUP_TRUSTED = os.getenv("PR_FOLLOWUP_TRUSTED") or ""
# The deliver stage waits for CI, so its wall-clock budget must exceed the CI timeout.
STAGE_WALLCLOCK_BUDGET_OVERRIDES["deliver"] = int(
    os.getenv("STAGE_BUDGET_DELIVER") or str(DELIVERY_CI_TIMEOUT_SEC + 600)
)

# Sandbox mode — when True, write-tools return mock results instead of real API calls
SANDBOX_MODE = os.getenv("SANDBOX_MODE", "false").lower() == "true"

# ---------------------------------------------------------------------------
# Command sandbox (utils/sandbox.py) — OS-level isolation for every shell
# command an agent chooses (run_command, test runs, compile gate). Unrelated to
# SANDBOX_MODE above, which mocks external write APIs.
# ---------------------------------------------------------------------------
# auto     — use the best backend for this OS (macOS: seatbelt); none → see REQUIRED
# seatbelt — macOS sandbox-exec
# appcontainer — Windows AppContainer (auto picks it there)
# off      — no OS isolation (policy + scrubbed env still apply)
COMMAND_SANDBOX = (os.getenv("COMMAND_SANDBOX") or "auto").strip().lower()
# When true and no sandbox backend is available, agent commands are refused
# (fail closed). Set false to run unsandboxed with a startup warning instead.
SANDBOX_REQUIRED = (os.getenv("SANDBOX_REQUIRED") or "true").lower() == "true"
# Network for sandboxed commands:
#   allowlist — localhost + SANDBOX_ALLOWED_DOMAINS through a filtering proxy
#   none      — localhost only
#   open      — unrestricted
SANDBOX_NETWORK = (os.getenv("SANDBOX_NETWORK") or "allowlist").strip().lower()
_DEFAULT_SANDBOX_DOMAINS = (
    # Python
    "pypi.org,files.pythonhosted.org,"
    # JavaScript
    "registry.npmjs.org,registry.yarnpkg.com,nodejs.org,"
    # Go
    "proxy.golang.org,sum.golang.org,index.golang.org,golang.org,go.dev,dl.google.com,"
    # Java / Kotlin
    "repo1.maven.org,repo.maven.apache.org,plugins.gradle.org,services.gradle.org,"
    "downloads.gradle.org,"
    # Rust / Ruby
    "crates.io,static.crates.io,index.crates.io,rubygems.org,"
    # Source hosting (read-only without credentials, which commands never get)
    "github.com,api.github.com,codeload.github.com,objects.githubusercontent.com,"
    "raw.githubusercontent.com"
)
SANDBOX_ALLOWED_DOMAINS = [
    d.strip().lower() for d in
    ((os.getenv("SANDBOX_ALLOWED_DOMAINS") or _DEFAULT_SANDBOX_DOMAINS) + ","
     + os.getenv("SANDBOX_EXTRA_DOMAINS", "")).split(",")
    if d.strip()
]
# Extra paths sandboxed commands may not read / may write (comma-separated).
SANDBOX_DENY_READ_EXTRA = [
    os.path.expanduser(p.strip()) for p in os.getenv("SANDBOX_DENY_READ_EXTRA", "").split(",")
    if p.strip()
]
# Where per-workspace install dirs (pip --user, npm -g, go install, ...) live.
# (An empty value in .env means "use the default", never "current directory".)
SANDBOX_STATE_DIR = os.path.abspath(os.path.expanduser(
    os.getenv("SANDBOX_STATE_DIR") or os.path.join(WORKSPACE_DIR, "_sandbox")
))
# Windows: extra toolchain folders (a JDK, Rust, ...) to make readable inside the
# sandbox; Python, Node and Go are found automatically. Copies of toolchains whose
# permissions we can't change (Program Files) are kept in SANDBOX_TOOLS_CACHE.
SANDBOX_TOOL_DIRS = [
    os.path.expanduser(p.strip()) for p in os.getenv("SANDBOX_TOOL_DIRS", "").split(",")
    if p.strip()
]
SANDBOX_TOOLS_CACHE = os.path.join(WORKSPACE_DIR, "_sandbox_tools")
SANDBOX_ALLOW_WRITE_EXTRA = [
    os.path.expanduser(p.strip()) for p in os.getenv("SANDBOX_ALLOW_WRITE_EXTRA", "").split(",")
    if p.strip()
]

# Google OAuth (Phase 3)
GOOGLE_CREDENTIALS_PATH = os.path.expanduser(
    os.getenv("GOOGLE_CREDENTIALS_PATH", "~/.ai-agents/google_credentials.json")
)
GOOGLE_TOKEN_PATH = os.path.expanduser(
    os.getenv("GOOGLE_TOKEN_PATH", "~/.ai-agents/google_token.json")
)

# Social media (Phase 4 — all optional)
TWITTER_API_KEY = os.getenv("TWITTER_API_KEY", "")
TWITTER_API_SECRET = os.getenv("TWITTER_API_SECRET", "")
TWITTER_ACCESS_TOKEN = os.getenv("TWITTER_ACCESS_TOKEN", "")
TWITTER_ACCESS_SECRET = os.getenv("TWITTER_ACCESS_SECRET", "")
LINKEDIN_ACCESS_TOKEN = os.getenv("LINKEDIN_ACCESS_TOKEN", "")
MEDIUM_TOKEN = os.getenv("MEDIUM_TOKEN", "")
STYLE_GUIDE_PATH = os.path.expanduser(
    os.getenv("STYLE_GUIDE_PATH", "~/.ai-agents/style_guide.md")
)

# Planner Recon (Two-Phase Planning)
RECON_SHALLOW_CLONE = True
RECON_MAX_CONFIG_FILES = 3
RECON_FILE_LISTING_DEPTH = 2
RECON_FILE_LISTING_LIMIT = 80
RECON_CONFIG_FILE_MAX_SIZE = 3000

# Phase 6 — Knowledge Agent (Second Brain)
KNOWLEDGE_CHUNK_SIZE      = int(os.getenv("KNOWLEDGE_CHUNK_SIZE", "800"))
KNOWLEDGE_CHUNK_OVERLAP   = int(os.getenv("KNOWLEDGE_CHUNK_OVERLAP", "100"))
KNOWLEDGE_TOP_K           = int(os.getenv("KNOWLEDGE_TOP_K", "5"))
KNOWLEDGE_EMBEDDING_MODEL = os.getenv("KNOWLEDGE_EMBEDDING_MODEL", "text-embedding-3-small")
KNOWLEDGE_DIR             = os.path.join(BASE_DIR, "knowledge")

# Phase 6 — Monitor Agent (Proactive Monitoring)
MONITOR_CHECK_INTERVAL    = int(os.getenv("MONITOR_CHECK_INTERVAL", "300"))

# Phase 6 — Synthesis Agent (Daily Briefing)
BRIEFING_LOOKBACK_HOURS   = int(os.getenv("BRIEFING_LOOKBACK_HOURS", "24"))

# Research Cache TTL — seconds before a cached research result is considered stale.
# Default 7 days. Time-sensitive queries ("latest", "today", etc.) use 1/7th of this.
RESEARCH_TTL_SECONDS = int(os.getenv("RESEARCH_TTL_SECONDS", str(7 * 24 * 3600)))

# ---------------------------------------------------------------------------
# Comparison harness (reference_agent + comparator)
# ---------------------------------------------------------------------------
# Set to true to enable the comparison harness globally. When true, any task
# with "compare": true in its JSON will automatically spawn a reference_agent
# task and a comparator task alongside the normal pipeline.
# Leave false to disable entirely — no reference or comparator tasks will be
# created even if the task JSON includes "compare": true.
COMPARISON_ENABLED = os.getenv("COMPARISON_ENABLED", "false").lower() == "true"