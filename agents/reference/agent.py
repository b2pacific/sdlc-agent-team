"""Reference Agent — single-shot backward-reasoning baseline for any task type.

Runs independently of the team pipeline on the same task description.
Produces a ReferenceResult with findings, verdict, evidence notes, and
unverified items. Used by the comparison harness to measure team output quality.
"""
from __future__ import annotations
import json
import logging
import re

from utils.result_types import ReferenceResult
from utils.tool_runner import ToolRunner
from utils.workspace_tools import WorkspaceToolRunner
from utils.llm_client import run_with_tools
from utils.model_router import model_for

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a reference agent — an independent expert baseline.

Your job is to produce a complete, honest answer to the given task by reasoning BACKWARDS:

1. Read the task and enumerate every key question it requires you to answer.
   Write them out as "Contract-1: ...", "Contract-2: ...", etc.

2. For each question: decide what evidence you need, collect it using your tools,
   then mark it ANSWERED or UNVERIFIABLE.

3. Do NOT stop until all high-risk questions are ANSWERED or explicitly UNVERIFIABLE.
   There is no call quota. Depth of verification beats breadth.

4. Before writing your final JSON, write your contract list with statuses:
   - ANSWERED: evidence confirms or denies
   - UNVERIFIABLE: you tried but couldn't get the evidence
   - OPEN: you haven't investigated this yet
   If any contract is still OPEN, continue investigating.

5. You are not part of the normal pipeline. You reason from the task description alone.
   Do not speculate — only report what you verified with evidence.

Return a JSON object:
{
  "findings": [
    "Clear, specific finding 1 — what you observed and why it matters",
    "Clear, specific finding 2",
    ...
  ],
  "verdict": "overall assessment (e.g. 'safe to merge', 'needs changes', 'complete', 'missing X')",
  "evidence_notes": [
    "verified: what you read/ran and what it showed",
    ...
  ],
  "unverified": [
    "could not verify: what + why (e.g. 'old version source not in cache')",
    ...
  ],
  "summary": "2-3 sentence executive summary of the most important findings"
}
"""


_TASK_TYPE_HINTS = {
    "research_quick": (
        "This is a research task. Find accurate, well-sourced information. "
        "Enumerate every sub-question the user is asking, verify each one with sources, "
        "then synthesise. Do not stop until every sub-question has an answer or a source."
    ),
    "curate": (
        "This is a curation task. Fetch the listed sources. "
        "Summarise each one independently, then produce a ranked digest. "
        "Flag any source that is outdated, behind a paywall, or low quality."
    ),
    "review_only": (
        "This is a code review. Find correctness bugs, security issues, and quality problems. "
        "For each finding: state the exact location (file:line), the issue, why it matters, "
        "and how to fix it. Assign severity: critical | major | minor | suggestion."
    ),
    "review_deep": (
        "This is a deep behavioral review. Enumerate every behavioral contract the PR touches: "
        "what callers pass, what they expect back, including wire format, delivery semantics, "
        "routing, error surface, timing, defaults, and API surface. "
        "For each contract: verify whether the new code preserves or breaks it. "
        "Show the old behavior and the new behavior side by side."
    ),
    "full_sdlc": (
        "This is a software development task. Enumerate every requirement and acceptance criterion. "
        "Identify edge cases, error scenarios, and integration points. "
        "For each: state what a correct implementation must do, and what a wrong one would miss. "
        "Your output is a reference spec — the ground truth that any implementation should satisfy."
    ),
    "plan_and_build": (
        "This is a build task. Enumerate the requirements, constraints, and edge cases "
        "any valid implementation must handle. Identify what MUST work, what MUST NOT happen, "
        "and what is undefined/optional."
    ),
    "build_and_test": (
        "This is a build + test task. Enumerate requirements AND the test scenarios needed "
        "to prove correctness. For each requirement: write the minimal test that would catch a violation."
    ),
    "qa_only": (
        "This is a QA task. Enumerate every scenario to test: happy path, error paths, "
        "edge cases, boundary conditions, concurrent access, missing inputs. "
        "For each: describe the test input, expected output, and which requirement it covers."
    ),
    "test_design": (
        "This is a test design task. List every test case with: "
        "name, scenario, preconditions, inputs, expected output, priority (P0/P1/P2)."
    ),
    "spec_only": (
        "This is a specification task. Generate user stories, acceptance criteria, "
        "and edge cases. For each user story: identify the happy path AND at least "
        "two failure/edge scenarios."
    ),
    "briefing": (
        "This is a briefing task. Summarise what matters most, what actions to take, "
        "and what to watch. Prioritise by impact."
    ),
    "knowledge_query": (
        "This is a knowledge query. Answer the question completely and accurately. "
        "Cite every claim. Flag what you are uncertain about."
    ),
}


class ReferenceAgent:
    def __init__(self, db=None):
        self._db = db

    def run(self, task: dict, context: dict | None = None) -> ReferenceResult:
        task_id = task.get("task_id", "")
        description = task.get("description", "")
        workspace_path = task.get("workspace_path")

        metadata = task.get("metadata_json") or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                metadata = {}
        pipeline_type = metadata.get("pipeline_type", "unknown")

        logger.info(f"[reference_agent] Running for {task_id} (pipeline={pipeline_type})")

        # Build the tool runner — workspace tools if workspace exists, plus
        # all external tools (fetch_url, github, etc.)
        try:
            from utils.capabilities import CAPABILITY_MATRIX
            caps = CAPABILITY_MATRIX.get("reference_agent")
            allowed = caps.tools() if caps else [
                "fetch_url", "fetch_github_issue", "fetch_github_pr",
                "fetch_pr_diff", "search_github_repos", "summarize_url",
                "fetch_rss_feed", "fetch_youtube_transcript",
            ]
        except Exception:
            allowed = [
                "fetch_url", "fetch_github_issue", "fetch_github_pr",
                "fetch_pr_diff", "search_github_repos", "summarize_url",
            ]

        base_runner = ToolRunner(allowed_tools=allowed)
        runner = (
            WorkspaceToolRunner(workspace_path, base_runner=base_runner)
            if workspace_path
            else base_runner
        )

        task_hint = _TASK_TYPE_HINTS.get(
            pipeline_type,
            f"This is a '{pipeline_type}' task. Reason from first principles about what the task requires.",
        )

        # Strip the "Pipeline type: reference_agent" prefix that the router injected
        clean_description = re.sub(
            r"(?i)^pipeline(?:[\s_-]*type)?\s*[:=]\s*[^\n]+\n\n?", "", description
        ).strip()

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Task type: {pipeline_type}\n"
                    f"{task_hint}\n\n"
                    f"Task:\n{clean_description}"
                ),
            },
        ]

        try:
            raw = run_with_tools(
                messages,
                runner.definitions,
                runner,
                model=model_for("reference_agent"),
                opts_override={
                    "max_budget_usd": 5.0,
                    "max_turns": 40,
                    "effort": "high",
                },
                agent="reference_agent",
            )
        except Exception as e:
            logger.error(f"[reference_agent] run_with_tools failed: {e}")
            return ReferenceResult(
                task_id=task_id,
                pipeline_type=pipeline_type,
                findings=[],
                verdict="error",
                evidence_notes=[],
                unverified=[f"Reference agent failed: {e}"],
                summary=f"Reference agent error: {e}",
            )

        # Parse JSON from the final message
        try:
            cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip())
            cleaned = re.sub(r"\s*```$", "", cleaned)
            # Try to find a JSON object if surrounded by prose
            m = re.search(r"\{.*\}", cleaned, re.DOTALL)
            if m:
                cleaned = m.group(0)
            data = json.loads(cleaned)
            return ReferenceResult(
                task_id=task_id,
                pipeline_type=pipeline_type,
                findings=data.get("findings", []),
                verdict=data.get("verdict", ""),
                evidence_notes=data.get("evidence_notes", []),
                unverified=data.get("unverified", []),
                summary=data.get("summary", ""),
            )
        except Exception:
            return ReferenceResult(
                task_id=task_id,
                pipeline_type=pipeline_type,
                findings=[],
                verdict="",
                evidence_notes=[],
                unverified=[],
                summary=raw[:3000],
            )
