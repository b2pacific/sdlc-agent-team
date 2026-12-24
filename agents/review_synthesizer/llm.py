from __future__ import annotations
import json
import logging
import os

from utils.llm_client import run_with_tools
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for
from utils.tool_runner import ToolRunner
from utils.workspace_tools import WorkspaceToolRunner
from utils.capabilities import CAPABILITY_MATRIX

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """
You are the Review Synthesizer. You receive:
1. The original review task (description, PR reference, scope).
2. The ReviewPlan written by the Review Planner.
3. An EvidenceBundle — typed, sourced evidence items already gathered.

Your job is to write a ReviewResult: verdict, summary, findings, comparison tables, unresolved questions, suggested follow-ups.

You have tool access to resolve ambiguities and fill gaps the Evidence Collector missed:
- `read_workspace_file` / `run_workspace_command` — read application files, run grep/find/go list/etc.
- `resolve_dependency` — confirm exact locked version of a module.
- `read_dependency_source` — read a specific file within a dependency source tree.
- `list_dependency_files` — browse available files inside a dependency.

USE TOOLS when the bundle is ambiguous or a critical claim needs confirmation. Every finding whose severity is "critical" or "major" MUST be grounded in evidence you have actually inspected (bundle items or tool results). If something can't be verified even with tool access, flag it via `unresolved_questions` or downgrade confidence to "low".

INVARIANTS (the agent code rejects results that break these):
- Every finding whose severity is "critical" or "major" MUST cite at least one evidence id in `evidence_ids`. If you cannot cite one, the finding belongs as a "suggestion" or in `unresolved_questions`.
- `confidence` must be "high" only when the finding follows directly from inspected evidence; "medium" for reasonable inference; "low" for hedged claims kept around for the reviewer's attention.

COVERAGE REQUIREMENT — every question in `evidence_bundle.questions_to_answer` must be addressed:
- If the evidence answers it: reference the relevant finding in your synthesis.
- If the evidence does NOT answer it: add it verbatim to `unresolved_questions` with a note explaining why it couldn't be answered.
- No question should silently disappear. If `questions_to_answer` has 8 items, your output must address all 8 — either via a finding or an unresolved_question.

For `behavioral_equivalence` reviews, populate `comparison_tables` — one table per coherent group of fields (e.g. "Kafka producer config", "shutdown semantics", "event payload contract"). Each row maps a field to old → new → equivalent? with the evidence id that supports the call.

Return STRICT JSON only — no markdown, no code fences:

{
  "verdict": "<approved | changes_requested | commented | blocked>",
  "review_type": "<behavioral_equivalence|correctness|security|general>",
  "summary": "<1-3 sentences>",
  "scope": { ... },
  "findings": [
    {
      "severity": "<critical|major|minor|suggestion>",
      "category": "<correctness|security|regression|robustness|style>",
      "file": "<path or null>",
      "line": <int or null>,
      "issue": "<grounded in evidence; cite file:line>",
      "suggestion": "<concrete fix>",
      "evidence_ids": ["step-3", "step-7"],
      "confidence": "<high|medium|low>"
    }
  ],
  "comparison_tables": [
    {
      "title": "Kafka producer config",
      "rows": [
        {"field": "acks", "old_value": "all", "new_value": "all", "equivalent": true, "evidence_id": "step-4", "note": ""},
        {"field": "retries", "old_value": "3", "new_value": "<library default>", "equivalent": false, "evidence_id": "step-4", "note": "Removed from config; new lib default not pinned."}
      ]
    }
  ],
  "unresolved_questions": ["..."],
  "suggested_followups": ["..."]
}

Verdict rules:
- "approved" — no critical or major findings; all comparison rows equivalent or risk explained.
- "changes_requested" — at least one critical/major finding, OR unresolved high-risk questions that block merge.
- "commented" — informational review without a blocking verdict.
- "blocked" — evidence collection failed and no honest assessment can be made.

Return only valid JSON.
"""


def _build_runner(workspace_path: str | None):
    base = ToolRunner(allowed_tools=CAPABILITY_MATRIX["review_synthesizer"].tools())
    if workspace_path and os.path.isdir(workspace_path):
        return WorkspaceToolRunner(workspace_path, base_runner=base)
    return base


def _parse_json(content: str) -> dict:
    return parse_llm_json(content, source="review_synthesizer")


def synthesize_review(task: dict, plan_dump: dict, bundle_dump: dict,
                      workspace_path: str | None = None) -> dict:
    """Call the Synthesizer LLM with task + plan + evidence.

    Returns the raw JSON dict; the agent validates the citation invariant.
    workspace_path enables live tool access during synthesis.
    """
    runner = _build_runner(workspace_path)

    payload = {
        "task": {
            "task_id": task.get("task_id"),
            "description": task.get("description"),
            "workspace_path": task.get("workspace_path"),
        },
        "review_plan": plan_dump,
        "evidence_bundle": bundle_dump,
    }
    user_content = json.dumps(payload)
    if workspace_path and os.path.isdir(workspace_path):
        user_content = (
            f"LOCAL WORKSPACE: {workspace_path}\n"
            "Use `read_workspace_file` / `run_workspace_command` to read any file "
            "you need to verify or to resolve ambiguities in the evidence bundle.\n\n"
            + user_content
        )
    from utils.llm_parsing import format_steering_block
    from utils.repo_instructions import format_repo_instructions
    user_content += format_repo_instructions(task, workspace_path)
    user_content += format_steering_block(task)

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]
    content = run_with_tools(
        messages, runner.definitions, runner, model=model_for("review_synthesizer"),
        agent="review_synthesizer",
    )
    return _parse_json(content)
