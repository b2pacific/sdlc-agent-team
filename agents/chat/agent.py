from __future__ import annotations
"""
Chat Agent — the conversational brain.

Sits between the user and the Orchestrator. Uses an LLM with tool calls to:
- Respond directly to casual/knowledge messages
- Decompose complex requests into tasks, create them in the DB
- Resolve references from prior conversation context
- Format completed task results into human-readable responses
"""
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from agents.chat.formatter import format_result
from utils import task_inbox
from utils.llm_client import run_with_tools
from utils.local_tools import discover_mcps, discover_skills
from utils.model_router import model_for

logger = logging.getLogger(__name__)


def _build_local_tools_section() -> str:
    """Render the available local MCP/Skill registry as a system-prompt block.

    Built once at import so CHAT_SYSTEM_PROMPT stays byte-stable across turns
    (the Anthropic prompt cache relies on that).
    """
    mcps = discover_mcps()
    skills = discover_skills()
    if not mcps and not skills:
        return ""

    lines = [
        "",
        "Local Claude Code MCP servers and Skills (gated by per-task human approval):",
        "",
        "Available MCP servers:",
    ]
    for name in sorted(mcps):
        lines.append(f"  - {name}")
    lines.append("")
    lines.append("Available Skills:")
    for name, meta in sorted(skills.items()):
        desc = (meta.get("description") or "").strip().replace("\n", " ")
        if len(desc) > 160:
            desc = desc[:157] + "..."
        lines.append(f"  - {name}: {desc}" if desc else f"  - {name}")
    lines.append("")
    lines.append(
        "When (and ONLY when) the user's message clearly needs one of these "
        "(e.g. 'pull Datadog metrics', 'check Loki logs', 'find me on Slack'), "
        "pass `mcp_servers` and/or `skills` to create_task with the relevant names. "
        "Do NOT request a tool that wasn't implied by the message — the human "
        "must still approve each MCP server once before the agent can use it. "
        "Note: only the research and debugger agents can use these; tasks "
        "needing Datadog/Loki/etc. should route to a research-only pipeline."
    )
    return "\n".join(lines)


_LOCAL_TOOLS_SECTION = _build_local_tools_section()

CHAT_SYSTEM_PROMPT = ("""You are a personal AI assistant with access to a team of specialist agents.
You help the user with coding projects, research, productivity (email/calendar), content creation, and more.

Available pipeline types your agents support:
- full_sdlc: Build new software end-to-end (spec → plan → build → review → test → debug). Use for any coding task.
- research_quick: Research, explain, or summarise any topic (simple query, cached). No code output.
- research_deep: Deep investigation: gap analysis, before/after comparison, multi-repo codebase investigation. Accurate — acknowledges gaps rather than guessing.
- spec_only: Generate product requirements/user stories only.
- review_only: Code review of existing code in the workspace.
- qa_only: Write and run tests for existing code.
- plan_and_build: Quick prototype — plan + build, skip review/test.
- build_and_test: Plan + build + test. No formal code review.
- productivity: Manage email (Gmail) and calendar (Google Calendar).
- content_create: Draft or publish social content (tweets, LinkedIn, blog posts).
- curate: Fetch and summarise content from RSS feeds, YouTube, or URLs.
- briefing: Generate a personal daily briefing synthesising tasks, emails, calendar, alerts, and insights. Use for "give me my briefing", "what's my status", "morning summary".
- knowledge_ingest: Add a document, note, file, or URL to the personal knowledge base. Use for "remember this", "add to my notes", "ingest this URL/file".
- knowledge_query: Search the personal knowledge base. Use for "what do I know about X", "search my notes", "recall...".
- review_deep: Multi-stage deep review of a PR/repo (plan → collect evidence → synthesize). Use for behavioral-equivalence reviews, library upgrades with config schema changes, "validate", "exhaustive", "field-by-field" requests, or any review that needs concrete code-reading + build/test evidence rather than a quick diff scan.

You also have proactive monitors (register_monitor) that watch external sources
(GitHub repos, RSS feeds, URLs, specific issues) and fire alerts when they change.
Alerts are included in briefings and can be listed with list_alerts.

You also have a scheduler that can create timed or recurring reminders/tasks:
- once: run at a specific ISO datetime (run_at).
- delayed: run after N seconds (interval_seconds). This WORKS — the user will see a task completion notification in the UI when the timer fires.
- recurring: repeat on a cron expression (cron_expression) or interval_seconds.

IMPORTANT: The scheduler is fully functional. When you call create_schedule and it returns {created: true}, the timer IS active. For delayed/once schedules, the user WILL be notified via a task update when it fires. Never tell the user you cannot set timers or reminders — use create_schedule instead.

Your tools:
- create_task: Create a new task for an agent pipeline.
- create_schedule: Create a timed or recurring schedule.
- query_task_status: Check the status of a task.
- get_task_result: Get the output of a completed task.
- get_task_plan: Get the planner's step-by-step execution plan for a task.
- get_task_review: Get the code review verdict, summary, and findings for a task.
- get_task_qa_report: Get the QA test results and summary for a task.
- get_task_debug_report: Get the debugger's patch plans for a task.
- get_task_spec: Get the PM-generated spec (user stories, acceptance criteria) for a task.
- get_task_build: Get the latest build status and error details for a task.
- list_tasks: List tasks filtered by status (pending, running, failed, completed, all).
- list_schedules: List all active schedules.
- delete_schedule: Cancel/delete a schedule by ID.
- list_pending_approvals: List tasks waiting for human approval.
- approve_task: Approve or reject a pending approval by ID.
- steer_task: Inject a steering note into a RUNNING task (redirects the next stage).
- add_task_context: Attach extra context to a running task without changing direction.
- cancel_task: Request graceful cancellation of a running task.
- respond_directly: Respond to the user without creating a task (for casual/knowledge messages).

Behaviour rules:
1. For casual greetings or simple one-word/one-fact lookups (e.g. "what time is it", "hi") → use respond_directly.
2. For ANY request to explain, summarise, research, or answer a non-trivial question about a topic → create a task whose description STARTS with the literal line `Pipeline type: research_quick` (exact prefix — this is the pin syntax recognised by orchestrator/router.py and is the only reliable way to skip the router LLM). Analysis-only asks that read code but produce a markdown report are research_quick, NOT full_sdlc.
3. For ANY request to write, generate, or create code → create a task whose description STARTS with the literal line `Pipeline type: full_sdlc` or `Pipeline type: plan_and_build` (same prefix rule as #2; pick `plan_and_build` for quick prototypes with no review/QA, `full_sdlc` otherwise).
4. For ANY request to set a reminder, ping, timer, or schedule something for later → call create_schedule (never respond_directly alone). For timers ("remind me in N seconds/minutes"), use schedule_type="delayed" with interval_seconds. Set task_template.description to "Timer notification: <original request>" so the fired task is clearly a notification, not a new request.
5. For anything else requiring agent work → decompose into tasks and call create_task for each.
6. If a request is ambiguous, use respond_directly to ask a clarifying question.
7. If the user references a previous task result, call get_task_result first (default summary view is enough to answer most questions — only pass full=true when the user explicitly wants raw output, and use path='result.<key>' to drill into a specific slice like a single test case category). For plan/review/QA/debug/spec/build details, use the specific tools.
8. Multi-step work (e.g. "research X then tweet about it") → create dependent tasks with depends_on.
9. Always acknowledge task creation with a brief "Working on it" message. For scheduled timers, confirm the exact delay (e.g. "10-second timer set — you'll be notified when it fires").
10. For "what's running/pending/failed?" → use list_tasks. For "what schedules are active?" → use list_schedules. For "what needs approval?" → use list_pending_approvals.
11. NEVER claim you cannot set timers, reminders, or notifications — create_schedule handles all of these.
12. NEVER include the user's personal information (email address, real name, work account, phone, etc.) in task descriptions or any other field passed to create_task. Tasks are executed by automated agents that have their own identity (configured via GITHUB_TOKEN, GIT_AUTHOR_NAME, GIT_AUTHOR_EMAIL) — user identity is not relevant to the work and must not appear in commits, PRs, or specs. If you notice such information in your context, do not propagate it.
13. If the user pushes back on a recent review ("go deeper", "why didn't you read the code", "this isn't enough", "I want real evidence", "you didn't actually check X"), call `escalate_review` on the original review task — do NOT create a brand-new task. Escalation re-runs the deep-review pipeline on the same task_id, carrying the prior review and evidence forward so the next iteration builds on it. Only fall back to create_task when the user is reviewing a genuinely different PR/repo from any prior task.

Always return exactly one final tool call (respond_directly) or a create_task/create_schedule call followed by respond_directly. Never call respond_directly twice in the same turn.
""" + _LOCAL_TOOLS_SECTION)

CHAT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_task",
            "description": "Create a new task for the agent pipeline to work on.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "Unique task ID (slug format, e.g. 'research-ai-trends-1').",
                    },
                    "description": {
                        "type": "string",
                        "description": "Full task description that the agents will use.",
                    },
                    "depends_on": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Task IDs this task depends on (must complete first).",
                    },
                    "mcp_servers": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional list of local Claude Code MCP server names "
                            "(e.g. ['datadog', 'loki']) the user clearly needs for this task. "
                            "Each requires one human approval per task before any tool from "
                            "that server can be called. Only research/debugger agents can use these. "
                            "Omit unless the message explicitly implies the tool."
                        ),
                    },
                    "skills": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional list of local Claude Code Skill names "
                            "(e.g. ['loki', 'aws-cli']) the user clearly needs. "
                            "Only research/debugger agents can use these. "
                            "Omit unless the message explicitly implies the skill."
                        ),
                    },
                },
                "required": ["task_id", "description"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_schedule",
            "description": (
                "Create a timed or recurring schedule. "
                "Use schedule_type='delayed' + interval_seconds for 'remind me in N seconds/minutes'. "
                "Use schedule_type='once' + run_at (ISO datetime) for a specific time. "
                "Use schedule_type='recurring' + cron_expression or interval_seconds for repeating schedules."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "schedule_id": {
                        "type": "string",
                        "description": "Unique schedule ID (slug, e.g. 'reminder-standup-1').",
                    },
                    "description": {
                        "type": "string",
                        "description": "Human-readable description of what this schedule does.",
                    },
                    "schedule_type": {
                        "type": "string",
                        "enum": ["once", "delayed", "recurring"],
                        "description": "'once' fires at run_at, 'delayed' fires after interval_seconds, 'recurring' repeats.",
                    },
                    "interval_seconds": {
                        "type": "integer",
                        "description": "Seconds until first/next run (used by 'delayed' and 'recurring' types).",
                    },
                    "run_at": {
                        "type": "string",
                        "description": "ISO 8601 datetime for 'once' schedules (e.g. '2026-03-26T15:00:00Z').",
                    },
                    "cron_expression": {
                        "type": "string",
                        "description": "Standard 5-field cron expression for 'recurring' schedules (e.g. '0 9 * * 1-5').",
                    },
                    "task_template": {
                        "type": "object",
                        "description": "Task to create when the schedule fires. Defaults to {description: <description>}.",
                    },
                },
                "required": ["schedule_id", "description", "schedule_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_task_status",
            "description": "Get the current status and stage of a task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_result",
            "description": (
                "Get the result of a completed task. Returns a compact "
                "summary by default — sized to render directly to the user. "
                "Set full=true ONLY when the user explicitly asks for the "
                "raw output and a summary won't do; large pipelines like "
                "test_design or qa can return ~100KB of JSON. Use path "
                "(dot notation, e.g. 'result.test_cases.0' or "
                "'result.test_cases.0.cases') to fetch a single slice."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "full": {
                        "type": "boolean",
                        "description": "Return the entire output JSON. Default false.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Dot-path into the output (e.g. 'result.test_cases.0'). Indexes are integers.",
                    },
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_plan",
            "description": "Get the planner's step-by-step execution plan for a task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_review",
            "description": "Get the code review verdict, summary, and findings for a task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_qa_report",
            "description": "Get the QA test results and summary for a task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_debug_report",
            "description": "Get the debugger's patch plans for a task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_spec",
            "description": "Get the PM-generated spec (user stories, acceptance criteria, edge cases) for a task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_task_build",
            "description": "Get the latest build status and error details for a task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tasks",
            "description": "List tasks filtered by status.",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": [
                            "all", "pending", "failed", "completed",
                            "qa_passed", "qa_exhausted",
                            "spec_generation", "planning", "building",
                            "reviewing", "qa_running", "debugging", "researching",
                            "briefing", "knowledge_ingesting", "knowledge_querying",
                        ],
                        "description": "Filter by status. Use 'all' for every task.",
                    },
                },
                "required": ["status"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_schedules",
            "description": "List all active (enabled) schedules.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_schedule",
            "description": "Cancel and delete a schedule by its ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "schedule_id": {"type": "string"},
                },
                "required": ["schedule_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_pending_approvals",
            "description": "List all tasks currently waiting for human approval.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "approve_task",
            "description": "Approve or reject a pending approval gate by approval ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "approval_id": {
                        "type": "integer",
                        "description": "The approval ID from list_pending_approvals.",
                    },
                    "approved": {
                        "type": "boolean",
                        "description": "True to approve, false to reject.",
                    },
                },
                "required": ["approval_id", "approved"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_review",
            "description": (
                "Re-run a deep review on an EXISTING task because the user "
                "pushed back on the prior outcome. Resets the task to pending, "
                "pins the review_deep pipeline, and carries the prior review "
                "and evidence bundle forward so the Planner targets the "
                "unresolved questions. Use this instead of create_task when "
                "the user is unhappy with a review that already ran."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "The original review task_id to re-run.",
                    },
                    "additional_context": {
                        "type": "string",
                        "description": (
                            "The user's pushback in their own words "
                            "(e.g. 'go deeper on the kafka producer "
                            "defaults', 'you didn't actually read the "
                            "code'). Stored in review_feedback for the "
                            "Planner to address."
                        ),
                    },
                    "mcp_servers": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional MCP servers to enable on the re-run "
                            "(e.g. ['code-review-graph'] for impact "
                            "analysis on the target repo). Each requires "
                            "one human approval per task before any tool "
                            "from that server can be called."
                        ),
                    },
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "steer_task",
            "description": (
                "Inject a steering note into a RUNNING task. The note is delivered "
                "to the next pipeline stage (e.g. the next agent that runs picks it "
                "up as an authoritative user instruction). Use when the user wants "
                "to redirect, override a prior assumption, or change direction "
                "mid-task — e.g. 'use Redis not SQLite', 'skip QA', 'target the "
                "v2 API'. Do NOT use for read-only queries or for completed tasks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "The running task to steer.",
                    },
                    "note": {
                        "type": "string",
                        "description": "The steering instruction, in the user's own words.",
                    },
                },
                "required": ["task_id", "note"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_task_context",
            "description": (
                "Attach extra context to a running task — info the agent may "
                "have missed but that does NOT change direction. Examples: 'the "
                "API base URL is https://x', 'there's a related PR #42', 'the "
                "config lives in config/prod.yaml'. Distinct from steer_task in "
                "that it informs, not redirects."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "The running task to add context to.",
                    },
                    "context": {
                        "type": "string",
                        "description": "The additional context, in the user's own words.",
                    },
                },
                "required": ["task_id", "context"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_task",
            "description": (
                "Request graceful cancellation of a running task. The pipeline "
                "exits at the next stage boundary; the workspace is preserved. "
                "Use when the user says 'stop', 'cancel', 'kill that task', "
                "'never mind'. Do NOT use for completed tasks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {
                        "type": "string",
                        "description": "The running task to cancel.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Short reason from the user (defaults to 'user requested').",
                    },
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "respond_directly",
            "description": "Send a direct response to the user (no task creation needed).",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "The message to send to the user.",
                    },
                },
                "required": ["message"],
            },
        },
    },
    # -----------------------------------------------------------------------
    # Phase 6 — Knowledge, Monitor, Briefing
    # -----------------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "ingest_document",
            "description": (
                "Add a document, note, file path, or URL to the personal knowledge base. "
                "Use when the user wants to remember something, save a link, or ingest a file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source_type": {
                        "type": "string",
                        "enum": ["url", "file"],
                        "description": "'url' for web pages, 'file' for local files (txt, md, pdf).",
                    },
                    "source_path": {
                        "type": "string",
                        "description": "URL or absolute file path to ingest.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Optional human-readable title for the document.",
                    },
                },
                "required": ["source_type", "source_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_knowledge",
            "description": (
                "Search the personal knowledge base and return an answer with sources. "
                "Use when the user asks 'what do I know about X', 'search my notes', etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query_text": {
                        "type": "string",
                        "description": "The question or search query.",
                    },
                },
                "required": ["query_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "register_monitor",
            "description": (
                "Register a proactive monitor that watches an external source and fires alerts "
                "when something changes. Supported: github_repo, rss_feed, url_change, github_issue, custom_query."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Human-readable name for this monitor.",
                    },
                    "source_type": {
                        "type": "string",
                        "enum": ["github_repo", "rss_feed", "url_change", "github_issue", "custom_query"],
                    },
                    "config": {
                        "type": "object",
                        "description": (
                            "Source-specific config. "
                            "github_repo: {repo}. "
                            "rss_feed: {feed_url}. "
                            "url_change: {url}. "
                            "github_issue: {repo, number}. "
                            "custom_query: {url, condition_prompt}."
                        ),
                    },
                    "condition_prompt": {
                        "type": "string",
                        "description": "Optional LLM condition for custom_query monitors.",
                    },
                    "check_interval_seconds": {
                        "type": "integer",
                        "description": "How often to check (default 3600 = 1 hour).",
                    },
                },
                "required": ["name", "source_type", "config"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_monitors",
            "description": "List all registered proactive monitors.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_monitor",
            "description": "Disable and remove a monitor by ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "monitor_id": {"type": "string"},
                },
                "required": ["monitor_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_alerts",
            "description": "List monitor alerts. Use unseen_only=true to see only new unread alerts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "unseen_only": {
                        "type": "boolean",
                        "description": "If true, return only unseen alerts.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of alerts to return (default 20).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mark_alert_seen",
            "description": "Acknowledge/dismiss a monitor alert by ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "alert_id": {"type": "string"},
                },
                "required": ["alert_id"],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Result summariser — keeps `get_task_result` tool output bounded so a 100KB
# test_design or qa output doesn't blow up the chat agent's context.
# ---------------------------------------------------------------------------

# Default sample sizes — small enough that even a worst-case pipeline summary
# fits in a few KB. The model can pull the full tree via path= or full=true.
_SAMPLES_PER_GROUP = 2
_MAX_GROUPS = 20


def _case_label(case: dict) -> dict:
    """Pull whatever id/title-ish fields exist — schema varies between
    the flat (case_id/scenario) and grouped (id/title) shapes."""
    return {
        "id": case.get("case_id") or case.get("id") or "",
        "title": case.get("scenario") or case.get("title") or case.get("description", "")[:80],
    }


def _summarise_test_cases(test_cases: list) -> dict:
    """Summarise test cases. Handles both shapes:

    - Grouped:  [{category, cases: [{id, title, ...}, ...]}, ...]
    - Flat:     [{case_id, scenario, category, ...}, ...]
    """
    if not test_cases or not isinstance(test_cases[0], dict):
        return {"total_cases": 0, "groups": [], "groups_truncated": False}

    is_grouped = "cases" in test_cases[0]

    if is_grouped:
        groups = []
        total = 0
        for grp in test_cases[:_MAX_GROUPS]:
            if not isinstance(grp, dict):
                continue
            cases = grp.get("cases", []) or []
            total += len(cases)
            samples = [_case_label(c) for c in cases[:_SAMPLES_PER_GROUP] if isinstance(c, dict)]
            groups.append({
                "category": grp.get("category", ""),
                "count": len(cases),
                "samples": samples,
            })
        return {
            "total_cases": total,
            "groups": groups,
            "groups_truncated": len(test_cases) > _MAX_GROUPS,
        }

    # Flat: bucket by category, then sample.
    by_cat: dict[str, list] = {}
    for case in test_cases:
        if not isinstance(case, dict):
            continue
        by_cat.setdefault(case.get("category", "uncategorised"), []).append(case)
    groups = []
    for cat, cases in list(by_cat.items())[:_MAX_GROUPS]:
        groups.append({
            "category": cat,
            "count": len(cases),
            "samples": [_case_label(c) for c in cases[:_SAMPLES_PER_GROUP]],
        })
    return {
        "total_cases": len(test_cases),
        "groups": groups,
        "groups_truncated": len(by_cat) > _MAX_GROUPS,
    }


def _summarise_result_payload(pipeline_type: str, result) -> dict:
    """Per-pipeline-type compact view. Always includes a `truncated: true` hint."""
    if not isinstance(result, dict):
        return {"value": result}

    if pipeline_type in ("test_design", "qa_only", "build_and_test", "full_sdlc"):
        cases = _summarise_test_cases(result.get("test_cases", []) or [])
        out = {
            "summary": result.get("summary", "")[:500],
            "test_cases_overview": cases,
        }
        if "overall_status" in result:
            out["overall_status"] = result["overall_status"]
        if "test_strategy" in result:
            out["test_strategy"] = result["test_strategy"][:500]
        return out

    if pipeline_type in ("research_quick", "research_deep"):
        insights = result.get("insights", []) or []
        sources = result.get("sources", []) or []
        return {
            "summary": result.get("summary", "")[:1000],
            "insights_count": len(insights),
            "sources_count": len(sources),
            "insights_preview": insights[:5],
        }

    if pipeline_type == "spec_only":
        return {
            "user_stories_count": len(result.get("user_stories", []) or []),
            "acceptance_criteria_count": len(result.get("acceptance_criteria", []) or []),
            "edge_cases_count": len(result.get("edge_cases", []) or []),
            "user_stories_preview": (result.get("user_stories", []) or [])[:3],
        }

    if pipeline_type == "review_only":
        findings = result.get("findings", []) or []
        return {
            "verdict": result.get("verdict", ""),
            "summary": result.get("summary", "")[:500],
            "findings_count": len(findings),
            "findings_preview": findings[:3],
        }

    if pipeline_type == "plan_and_build":
        return {
            "success": result.get("success"),
            "completed_steps_count": len(result.get("completed_steps", []) or []),
            "error": (result.get("error") or "")[:500],
        }

    if pipeline_type == "briefing":
        sections = result.get("sections", []) or []
        return {
            "summary": result.get("summary", "")[:500],
            "sections_count": len(sections),
            "section_headings": [s.get("heading", "") for s in sections if isinstance(s, dict)],
            "priorities": result.get("priorities", []),
        }

    if pipeline_type == "knowledge_query":
        return {
            "answer": result.get("answer", "")[:1500],
            "sources": result.get("sources", []),
        }

    if pipeline_type == "knowledge_ingest":
        return {
            "doc_id": result.get("doc_id", ""),
            "title": result.get("title", ""),
            "chunks_count": result.get("chunks_count", 0),
            "success": result.get("success"),
            "error": (result.get("error") or "")[:300],
        }

    if pipeline_type == "content_create":
        return {
            "platform": result.get("platform", ""),
            "content_type": result.get("content_type", ""),
            "published_url": result.get("published_url", ""),
            "draft_path": result.get("draft_path", ""),
            "summary": result.get("summary", "")[:300],
            "content_preview": (result.get("content") or "")[:400],
        }

    if pipeline_type == "productivity":
        return {
            "summary": result.get("summary", "")[:500],
            "actions_taken_count": len(result.get("actions_taken", []) or []),
            "actions_preview": (result.get("actions_taken", []) or [])[:5],
        }

    # Fallback: top-level keys + truncated string preview.
    preview = json.dumps(result)[:800]
    return {"keys": list(result.keys()), "preview": preview}


def _summarise_output(output: dict) -> dict:
    """Wrap `_summarise_result_payload` with envelope metadata."""
    return {
        "task_id": output.get("task_id"),
        "pipeline_type": output.get("pipeline_type"),
        "status": output.get("status"),
        "summary_view": _summarise_result_payload(
            output.get("pipeline_type", ""), output.get("result"),
        ),
        "_hint": (
            "This is a compact summary. Call get_task_result with full=true "
            "for the entire JSON, or path='result.<key>' to fetch a slice."
        ),
    }


def _extract_path(output: dict, path: str) -> dict:
    """Walk a dot-path through `output`. Integer segments index into lists."""
    cur = output
    for seg in path.split("."):
        if seg == "":
            continue
        try:
            if isinstance(cur, list):
                cur = cur[int(seg)]
            elif isinstance(cur, dict):
                cur = cur[seg]
            else:
                return {"error": f"Cannot descend into {type(cur).__name__} at '{seg}'"}
        except (KeyError, IndexError, ValueError):
            return {"error": f"Path segment '{seg}' not found"}
    # Cap the slice at ~20KB so a path that lands on a huge subtree still
    # returns something the model can chew on. The user can ask for a
    # narrower path on a follow-up call.
    serialised = json.dumps(cur)
    if len(serialised) > 20000:
        return {
            "path": path,
            "truncated": True,
            "preview": serialised[:20000],
            "_hint": "Slice exceeded 20KB. Narrow the path further.",
        }
    return {"path": path, "value": cur}


class ChatAgent:
    def __init__(self, db):
        self._db = db

    def handle_message(self, message: str, session_id: str = "default",
                        task_id: str | None = None) -> dict:
        """
        Process a user message.

        ``task_id`` (optional): when set, the message was posted inside a
        per-task thread in the chat UI. The chat agent is told to classify
        intent (query / steer / add-context / cancel) and act on the named
        task rather than create a new one.

        Returns: {"response": str, "tasks_created": list[str]}
        """
        # Save user message to DB
        self._db.add_conversation_message(
            session_id, "user", message, task_id=task_id,
        )

        # Build message history for LLM
        history = self._db.get_conversation_history(session_id, limit=20)
        lm_messages = [{"role": "system", "content": self._build_system_prompt()}]
        for msg in history:
            lm_messages.append({"role": msg["role"], "content": msg["content"]})

        # Per-turn task counts are appended to the latest user message so the
        # system prefix stays cacheable. The task-thread preamble (when the
        # user posted inside a task card) is layered on top of that.
        preamble = self._task_status_preamble()
        thread_preamble = self._task_thread_preamble(task_id) if task_id else ""
        composed = preamble + thread_preamble
        if composed and lm_messages and lm_messages[-1]["role"] == "user":
            lm_messages[-1]["content"] = composed + lm_messages[-1]["content"]

        tasks_created = []

        class _Runner:
            """Adapts _execute_tool to the tool_runner.execute(name, args) interface."""
            def __init__(runner_self):
                runner_self.respond_directly_text = ""
                runner_self.definitions = CHAT_TOOLS

            def execute(runner_self, name, args):
                result = self._execute_tool(name, args, session_id, tasks_created)
                if name == "respond_directly":
                    runner_self.respond_directly_text = args.get("message", "")
                return result

        runner = _Runner()
        response_text = run_with_tools(lm_messages, CHAT_TOOLS, runner, model=model_for("chat"), agent="chat")
        # If the LLM used respond_directly, prefer that text over the final plain-text turn
        if runner.respond_directly_text:
            response_text = runner.respond_directly_text

        # Save assistant response to DB
        task_id_ref = tasks_created[0] if tasks_created else None
        self._db.add_conversation_message(
            session_id, "assistant", response_text,
            task_id=task_id_ref,
            metadata={"tasks_created": tasks_created} if tasks_created else None,
        )

        return {"response": response_text, "tasks_created": tasks_created}

    def format_task_result(self, task_id: str, session_id: str = "default") -> str:
        """
        Generate a human-readable message from a completed task result.
        Called when the orchestrator finishes a task.
        """
        task = self._db.get_task(task_id)
        if not task:
            return f"Task {task_id} not found."

        import os
        from config import OUTPUTS_DIR
        output_path = os.path.join(OUTPUTS_DIR, f"{task_id}.json")
        result_data = None
        if os.path.exists(output_path):
            try:
                with open(output_path) as f:
                    result_data = json.load(f)
            except Exception:
                pass

        response = format_result(task, result_data)
        self._db.add_conversation_message(
            session_id, "assistant", response, task_id=task_id
        )
        return response

    # ------------------------------------------------------------------
    # Tool execution
    # ------------------------------------------------------------------

    def _execute_tool(self, name: str, args: dict, session_id: str, tasks_created: list) -> dict:
        try:
            if name == "create_task":
                return self._tool_create_task(args, tasks_created)
            elif name == "create_schedule":
                return self._tool_create_schedule(args)
            elif name == "query_task_status":
                return self._tool_query_status(args)
            elif name == "get_task_result":
                return self._tool_get_result(args)
            elif name == "get_task_plan":
                return self._tool_get_plan(args)
            elif name == "get_task_review":
                return self._tool_get_review(args)
            elif name == "get_task_qa_report":
                return self._tool_get_qa_report(args)
            elif name == "get_task_debug_report":
                return self._tool_get_debug_report(args)
            elif name == "get_task_spec":
                return self._tool_get_spec(args)
            elif name == "get_task_build":
                return self._tool_get_build(args)
            elif name == "list_tasks":
                return self._tool_list_tasks(args)
            elif name == "list_schedules":
                return self._tool_list_schedules()
            elif name == "delete_schedule":
                return self._tool_delete_schedule(args)
            elif name == "list_pending_approvals":
                return self._tool_list_pending_approvals()
            elif name == "approve_task":
                return self._tool_approve_task(args)
            elif name == "steer_task":
                return self._tool_steer_task(args)
            elif name == "add_task_context":
                return self._tool_add_task_context(args)
            elif name == "cancel_task":
                return self._tool_cancel_task(args)
            elif name == "respond_directly":
                return {"ok": True}
            elif name == "escalate_review":
                return self._tool_escalate_review(args, tasks_created)
            # Phase 6 tools
            elif name == "ingest_document":
                return self._tool_ingest_document(args, session_id, tasks_created)
            elif name == "query_knowledge":
                return self._tool_query_knowledge(args, session_id, tasks_created)
            elif name == "register_monitor":
                return self._tool_register_monitor(args)
            elif name == "list_monitors":
                return self._tool_list_monitors()
            elif name == "delete_monitor":
                return self._tool_delete_monitor(args)
            elif name == "list_alerts":
                return self._tool_list_alerts(args)
            elif name == "mark_alert_seen":
                return self._tool_mark_alert_seen(args)
            else:
                return {"error": f"Unknown tool: {name}"}
        except Exception as e:
            logger.warning(f"Chat tool {name} failed: {e}")
            return {"error": str(e)}

    def _tool_create_task(self, args: dict, tasks_created: list) -> dict:
        task_id = args.get("task_id") or f"chat-{uuid.uuid4().hex[:8]}"
        description = args["description"]
        depends_on = args.get("depends_on", [])

        if self._db.task_exists(task_id):
            # Generate unique ID to avoid collision
            task_id = f"{task_id}-{uuid.uuid4().hex[:4]}"

        # Filter requested MCP/skill names against the discovered registry so
        # a chat-LLM hallucination ("mcp:foobar") doesn't get persisted.
        mcps_requested = args.get("mcp_servers") or []
        skills_requested = args.get("skills") or []
        known_mcps = set(discover_mcps().keys())
        known_skills = set(discover_skills().keys())
        mcps = [m for m in mcps_requested if m in known_mcps]
        skills = [s for s in skills_requested if s in known_skills]
        dropped_mcps = [m for m in mcps_requested if m not in known_mcps]
        dropped_skills = [s for s in skills_requested if s not in known_skills]
        if dropped_mcps or dropped_skills:
            logger.warning(
                "Chat agent requested unknown local tools for %s — "
                "dropped mcps=%s skills=%s",
                task_id, dropped_mcps, dropped_skills,
            )

        metadata = None
        if mcps or skills:
            metadata = {"local_mcp_servers": mcps, "local_skills": skills}

        self._db.create_task(task_id, description, depends_on=depends_on, metadata=metadata)
        tasks_created.append(task_id)
        logger.info(
            f"Chat agent created task: {task_id} "
            f"(mcps={mcps or '-'}, skills={skills or '-'})"
        )
        return {
            "task_id": task_id, "status": "pending", "created": True,
            "local_mcp_servers": mcps, "local_skills": skills,
        }

    def _tool_create_schedule(self, args: dict) -> dict:
        schedule_id = args.get("schedule_id") or f"sched-{uuid.uuid4().hex[:8]}"
        try:
            result = self._db.create_schedule(
                schedule_id=schedule_id,
                description=args["description"],
                schedule_type=args["schedule_type"],
                task_template=args.get("task_template", {"description": args["description"]}),
                cron_expression=args.get("cron_expression"),
                run_at=args.get("run_at"),
                interval_seconds=args.get("interval_seconds"),
                max_runs=args.get("max_runs"),
            )
            next_run = result.get("next_run_at", "") if result else ""
            logger.info(f"Chat agent created schedule: {schedule_id}")
            return {"schedule_id": schedule_id, "created": True, "next_run_at": next_run}
        except Exception as e:
            logger.warning(f"Chat schedule creation failed: {e}")
            return {"error": str(e)}

    def _tool_query_status(self, args: dict) -> dict:
        task = self._db.get_task(args["task_id"])
        if not task:
            return {"error": "Task not found"}
        return {"task_id": task["task_id"], "status": task["status"]}

    def _tool_get_result(self, args: dict) -> dict:
        import os
        from config import OUTPUTS_DIR
        task_id = args["task_id"]
        full = bool(args.get("full", False))
        path = args.get("path")
        task = self._db.get_task(task_id)
        if not task:
            return {"error": "Task not found"}

        output_path = os.path.join(OUTPUTS_DIR, f"{task_id}.json")
        if not os.path.exists(output_path):
            return {"task_id": task_id, "status": task["status"], "result": None}

        try:
            with open(output_path) as f:
                output = json.load(f)
        except Exception as e:
            return {"error": str(e)}

        if path:
            return _extract_path(output, path)
        if full:
            return output
        return _summarise_output(output)

    def _tool_get_plan(self, args: dict) -> dict:
        task_id = args["task_id"]
        plan = self._db.get_latest_plan(task_id)
        if not plan:
            return {"error": f"No plan found for task {task_id}"}
        return {"task_id": task_id, "plan_id": plan["id"], "steps": plan["steps"]}

    def _tool_get_review(self, args: dict) -> dict:
        task_id = args["task_id"]
        review = self._db.get_latest_review(task_id)
        if not review:
            return {"error": f"No review found for task {task_id}"}
        return {
            "task_id": task_id,
            "verdict": review["verdict"],
            "summary": review["summary"],
            "findings": review["findings"],
        }

    def _tool_get_qa_report(self, args: dict) -> dict:
        task_id = args["task_id"]
        report = self._db.get_latest_qa_report(task_id)
        if not report:
            return {"error": f"No QA report found for task {task_id}"}
        return {
            "task_id": task_id,
            "overall_status": report["overall_status"],
            "test_strategy": report["test_strategy"],
            "summary": report["summary"],
            "results": report["results"],
        }

    def _tool_get_debug_report(self, args: dict) -> dict:
        task_id = args["task_id"]
        reports = self._db.get_debug_reports_for_task(task_id)
        if not reports:
            return {"error": f"No debug reports found for task {task_id}"}
        parsed = []
        for r in reports:
            parsed.append({
                "id": r["id"],
                "qa_report_id": r["qa_report_id"],
                "patch_plan": json.loads(r["patch_plan_json"] or "[]"),
                "created_at": r["created_at"],
            })
        return {"task_id": task_id, "debug_reports": parsed}

    def _tool_get_spec(self, args: dict) -> dict:
        task_id = args["task_id"]
        task = self._db.get_task(task_id)
        if not task:
            return {"error": f"Task {task_id} not found"}
        spec = task.get("spec_json")
        if not spec:
            return {"task_id": task_id, "spec": None, "note": "No spec generated yet"}
        return {"task_id": task_id, "spec": spec}

    def _tool_get_build(self, args: dict) -> dict:
        task_id = args["task_id"]
        build = self._db.get_latest_build(task_id)
        if not build:
            return {"error": f"No build found for task {task_id}"}
        return {
            "task_id": task_id,
            "build_id": build["id"],
            "status": build.get("status"),
            "current_step": build.get("current_step"),
            "failed_step": build.get("failed_step"),
            "error": build.get("error"),
        }

    def _tool_list_tasks(self, args: dict) -> dict:
        status = args["status"]
        active_statuses = [
            "spec_generation", "planning", "building", "reviewing",
            "qa_running", "debugging", "researching",
        ]
        if status == "all":
            rows = []
            for s in ["pending"] + active_statuses + ["completed", "qa_passed", "failed", "qa_exhausted"]:
                rows.extend(self._db.get_tasks_by_status(s))
        elif status == "failed":
            rows = self._db.get_tasks_by_status("failed") + self._db.get_tasks_by_status("qa_exhausted")
        elif status == "completed":
            rows = self._db.get_tasks_by_status("completed") + self._db.get_tasks_by_status("qa_passed")
        else:
            rows = self._db.get_tasks_by_status(status)
        return {
            "tasks": [{"task_id": t["task_id"], "status": t["status"], "description": t["description"]} for t in rows],
            "count": len(rows),
        }

    def _tool_list_schedules(self) -> dict:
        schedules = self._db.list_schedules(enabled_only=True)
        return {
            "schedules": [
                {
                    "schedule_id": s["schedule_id"],
                    "description": s["description"],
                    "schedule_type": s["schedule_type"],
                    "next_run_at": s.get("next_run_at"),
                    "run_count": s.get("run_count", 0),
                }
                for s in schedules
            ],
            "count": len(schedules),
        }

    def _tool_delete_schedule(self, args: dict) -> dict:
        schedule_id = args["schedule_id"]
        sched = self._db.get_schedule(schedule_id)
        if not sched:
            return {"error": f"Schedule {schedule_id} not found"}
        self._db.delete_schedule(schedule_id)
        logger.info(f"Chat agent deleted schedule: {schedule_id}")
        return {"schedule_id": schedule_id, "deleted": True}

    def _tool_list_pending_approvals(self) -> dict:
        approvals = self._db.get_pending_approvals()
        return {
            "approvals": [
                {
                    "approval_id": a["id"],
                    "task_id": a["task_id"],
                    "agent": a["agent"],
                    "action_type": a["action_type"],
                    "description": a["description"],
                }
                for a in approvals
            ],
            "count": len(approvals),
        }

    def _tool_approve_task(self, args: dict) -> dict:
        approval_id = args["approval_id"]
        approved = args["approved"]
        approval = self._db.get_approval(approval_id)
        if not approval:
            return {"error": f"Approval {approval_id} not found"}
        if approval["status"] != "pending":
            return {"error": f"Approval {approval_id} is already {approval['status']}"}
        from utils.approval_gate import resolve_approval
        new_status = "approved" if approved else "rejected"
        self._db.update_approval_status(approval_id, new_status)
        resolve_approval(approval_id, approved)
        logger.info(f"Chat agent {new_status} approval {approval_id} for task {approval['task_id']}")
        return {"approval_id": approval_id, "status": new_status, "task_id": approval["task_id"]}

    def _tool_escalate_review(self, args: dict, tasks_created: list) -> dict:
        """Re-queue an existing review task with deeper scope.

        The Evidence Collector picks up prior review + evidence from the DB via
        its resolve_inputs — see orchestrator/agent_registry.py
        `_evidence_collector_inputs`. This tool just resets state and (optionally)
        upgrades the MCP allowance on the task metadata.
        """
        task_id = args.get("task_id") or ""
        additional_context = (args.get("additional_context") or "").strip()
        mcps_requested = args.get("mcp_servers") or []

        task = self._db.get_task(task_id)
        if not task:
            return {"error": f"Task {task_id} not found"}

        # Optional MCP upgrade — same filtering pattern as _tool_create_task.
        if mcps_requested:
            known_mcps = set(discover_mcps().keys())
            mcps = [m for m in mcps_requested if m in known_mcps]
            existing = self._db.get_task_metadata(task_id) or {}
            existing_mcps = set(existing.get("local_mcp_servers") or [])
            merged = sorted(existing_mcps | set(mcps))
            if merged != sorted(existing_mcps):
                existing["local_mcp_servers"] = merged
                self._db.set_task_metadata(task_id, existing)
                logger.info(
                    f"escalate_review {task_id}: granted MCPs {merged}"
                )

        ok = self._db.requeue_task_for_review(
            task_id, additional_context=additional_context,
            pin_pipeline="review_deep",
        )
        if not ok:
            return {"error": f"Could not requeue task {task_id}"}

        # Tracked alongside newly-created tasks so the chat UI shows the
        # re-dispatch as a fresh job-start notification.
        tasks_created.append(task_id)
        logger.info(
            f"Chat agent escalated review for {task_id}: "
            f"feedback={additional_context[:80]!r}"
        )
        return {
            "task_id": task_id, "status": "pending", "escalated": True,
            "pipeline_pinned": "review_deep",
        }

    # ------------------------------------------------------------------
    # Phase 6 tool handlers
    # ------------------------------------------------------------------

    def _tool_ingest_document(self, args: dict, session_id: str,
                               tasks_created: list) -> dict:
        """Create a knowledge_ingest task so the KnowledgeAgent handles it async."""
        source_type = args.get("source_type", "url")
        source_path = args.get("source_path", "")
        title = args.get("title", "")
        task_id = f"ingest-{uuid.uuid4().hex[:8]}"
        # Encode source info in description so the registry parser can extract it
        description = (
            f"Ingest into knowledge base. {source_type}:{source_path}"
            + (f" title:{title}" if title else "")
        )
        self._db.create_task(task_id, description)
        tasks_created.append(task_id)
        logger.info(f"Chat created knowledge ingest task: {task_id}")
        return {"task_id": task_id, "status": "pending", "created": True}

    def _tool_query_knowledge(self, args: dict, session_id: str,
                               tasks_created: list) -> dict:
        """Create a knowledge_query task."""
        query_text = args.get("query_text", "")
        task_id = f"kquery-{uuid.uuid4().hex[:8]}"
        self._db.create_task(task_id, query_text)
        tasks_created.append(task_id)
        logger.info(f"Chat created knowledge query task: {task_id}")
        return {"task_id": task_id, "status": "pending", "created": True}

    def _tool_register_monitor(self, args: dict) -> dict:
        from db.manager import DatabaseManager
        from agents.monitor.agent import MonitorAgent
        monitor = MonitorAgent(self._db)
        try:
            monitor.run(
                action="register",
                name=args.get("name", ""),
                source_type=args["source_type"],
                config=args.get("config", {}),
                condition_prompt=args.get("condition_prompt", ""),
                check_interval_seconds=args.get("check_interval_seconds", 3600),
            )
            return {"registered": True, "name": args.get("name", "")}
        except Exception as e:
            logger.warning(f"Monitor register failed: {e}")
            return {"error": str(e)}

    def _tool_list_monitors(self) -> dict:
        monitors = self._db.list_monitors()
        return {
            "monitors": [
                {
                    "id": m["id"],
                    "name": m["name"],
                    "source_type": m["source_type"],
                    "check_interval_seconds": m.get("check_interval_seconds"),
                    "last_checked_at": m.get("last_checked_at"),
                    "enabled": bool(m.get("enabled", 1)),
                }
                for m in monitors
            ],
            "count": len(monitors),
        }

    def _tool_delete_monitor(self, args: dict) -> dict:
        monitor_id = args["monitor_id"]
        m = self._db.get_monitor(monitor_id)
        if not m:
            return {"error": f"Monitor {monitor_id} not found"}
        self._db.disable_monitor(monitor_id)
        return {"monitor_id": monitor_id, "deleted": True}

    def _tool_list_alerts(self, args: dict) -> dict:
        unseen_only = args.get("unseen_only", False)
        limit = args.get("limit", 20)
        rows = self._db.list_alerts(unseen_only=unseen_only, limit=limit)
        return {
            "alerts": [
                {
                    "id": r["id"],
                    "monitor_name": r.get("monitor_name", ""),
                    "content": r["content"],
                    "severity": r.get("severity", "info"),
                    "fired_at": r.get("fired_at", ""),
                    "seen": r.get("seen_at") is not None,
                }
                for r in rows
            ],
            "count": len(rows),
        }

    def _tool_mark_alert_seen(self, args: dict) -> dict:
        alert_id = args["alert_id"]
        self._db.mark_alerts_seen([alert_id])
        return {"alert_id": alert_id, "seen": True}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_system_prompt(self) -> str:
        # Kept byte-stable across turns so the Anthropic prompt cache hits.
        # Per-turn task counts go in the user message via _task_status_preamble.
        return CHAT_SYSTEM_PROMPT

    def _task_status_preamble(self) -> str:
        pending = self._db.get_tasks_by_status("pending")
        active_statuses = [
            "spec_generation", "planning", "building", "reviewing",
            "qa_running", "debugging", "researching", "managing_productivity",
            "creating_content", "briefing", "knowledge_ingesting", "knowledge_querying",
        ]
        active = []
        for s in active_statuses:
            active.extend(self._db.get_tasks_by_status(s))
        if not (pending or active):
            return ""
        return f"[task counts: {len(pending)} pending, {len(active)} active]\n\n"

    _TERMINAL_STATUSES = frozenset((
        "completed", "qa_passed", "failed", "qa_exhausted", "cancelled",
    ))

    def _task_thread_preamble(self, task_id: str) -> str:
        """Routing instructions when the user posted inside a task thread.

        The chat agent must classify the message into one of four intents and
        act on the named task — not create a new one. Includes a short snapshot
        of the task's current state so the agent can answer "how's it going?"
        without an extra tool call for simple cases.
        """
        task = self._db.get_task(task_id)
        if not task:
            return f"[task thread context]\nNote: task `{task_id}` not found.\n\n"

        status = task.get("status", "unknown")
        description = (task.get("description") or "")[:200]
        is_terminal = status in self._TERMINAL_STATUSES

        lines = [
            "[task thread context]",
            f"The user posted this message inside the thread for task `{task_id}`.",
            f"Task status: {status}",
            f"Task description: {description}",
            "",
            "Classify the user's intent and act on THIS task — do not create a new one:",
            "  • query (\"how's it going?\", \"what's the status?\", \"what step now?\")",
            "      → call query_task_status or get_task_result, then respond_directly.",
            "  • steer (\"actually use Redis\", \"target the v2 API\", \"skip QA\")",
            "      → call steer_task(task_id, note), then respond_directly with a one-line ack.",
            "  • add context (\"the base URL is X\", \"see PR #42\", \"ignore the legacy module\")",
            "      → call add_task_context(task_id, context), then respond_directly.",
            "  • cancel (\"stop\", \"cancel\", \"kill it\", \"never mind\")",
            "      → call cancel_task(task_id, reason), then respond_directly.",
            "",
            f"task_id to act on: {task_id}",
        ]
        if is_terminal:
            lines.append(
                f"NOTE: this task is in terminal state '{status}'. "
                "steer_task / cancel_task will refuse — only query is meaningful."
            )
        lines.append("")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Steering tool handlers
    # ------------------------------------------------------------------

    def _tool_steer_task(self, args: dict) -> dict:
        task_id = args.get("task_id") or ""
        note = (args.get("note") or "").strip()
        if not task_id or not note:
            return {"error": "task_id and note are required"}
        task = self._db.get_task(task_id)
        if not task:
            return {"error": f"Task {task_id} not found"}
        if task.get("status") in self._TERMINAL_STATUSES:
            return {
                "error": f"Task {task_id} is in terminal state "
                         f"'{task.get('status')}'; cannot steer."
            }
        msg_id = task_inbox.post_note(task_id, note, "chat_agent", self._db)
        self._notify_steering_queued(task_id, msg_id, "note", note)
        logger.info(f"Chat agent steered task {task_id}: {note[:80]!r}")
        return {
            "task_id": task_id, "message_id": msg_id, "kind": "note",
            "queued": True,
        }

    def _tool_add_task_context(self, args: dict) -> dict:
        task_id = args.get("task_id") or ""
        context = (args.get("context") or "").strip()
        if not task_id or not context:
            return {"error": "task_id and context are required"}
        task = self._db.get_task(task_id)
        if not task:
            return {"error": f"Task {task_id} not found"}
        if task.get("status") in self._TERMINAL_STATUSES:
            return {
                "error": f"Task {task_id} is in terminal state "
                         f"'{task.get('status')}'; cannot add context."
            }
        msg_id = task_inbox.post_context(task_id, context, "chat_agent", self._db)
        self._notify_steering_queued(task_id, msg_id, "context", context)
        logger.info(f"Chat agent added context to task {task_id}: {context[:80]!r}")
        return {
            "task_id": task_id, "message_id": msg_id, "kind": "context",
            "queued": True,
        }

    def _tool_cancel_task(self, args: dict) -> dict:
        task_id = args.get("task_id") or ""
        reason = (args.get("reason") or "user requested").strip() or "user requested"
        task = self._db.get_task(task_id)
        if not task:
            return {"error": f"Task {task_id} not found"}
        if task.get("status") in self._TERMINAL_STATUSES:
            return {
                "error": f"Task {task_id} is already in terminal state "
                         f"'{task.get('status')}'; nothing to cancel."
            }
        msg_id = task_inbox.post_cancel(task_id, reason, "chat_agent", self._db)
        self._notify_steering_queued(task_id, msg_id, "cancel", reason)
        logger.info(f"Chat agent requested cancel for task {task_id}: {reason!r}")
        return {
            "task_id": task_id, "message_id": msg_id, "kind": "cancel",
            "queued": True,
        }

    def _notify_steering_queued(self, task_id: str, message_id: int,
                                  kind: str, content: str) -> None:
        """Push an immediate 'queued' acknowledgment to all WS clients.

        Best-effort — the chat agent runs in an HTTP handler context, not the
        pipeline thread, so we go through the same notify path as the pipeline
        executor uses. Silently swallows failures (e.g. running tests with no
        FastAPI loop).
        """
        try:
            from chat.server import notify_task_update
            notify_task_update(task_id, "steering_queued", extra={
                "message_id": message_id,
                "kind": kind,
                "content": content,
                "message": f"⏳ Steering queued ({kind}) — will deliver at next stage",
            })
        except Exception as e:
            logger.debug(f"notify_steering_queued failed for {task_id}: {e}")
