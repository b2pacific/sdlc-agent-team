from __future__ import annotations
import json
import logging

from utils.result_types import EvidenceBundle, Evidence
from utils.tool_runner import ToolRunner
from utils.workspace_tools import WorkspaceToolRunner
from utils.capabilities import CAPABILITY_MATRIX
from utils.llm_client import run_with_tools
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for
from agents.evidence_collector.llm import SYSTEM_PROMPT
from config import (
    CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_BUDGET_USD,
    CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_TURNS,
    CLAUDE_CODE_EVIDENCE_COLLECTOR_EFFORT,
)

logger = logging.getLogger(__name__)

# Per evidence-type content caps. Library source files (dep_compare) and PR
# diffs need more headroom than command output, where the critical change may
# appear hundreds of lines into the file.
_CONTENT_CAPS: dict[str, int] = {
    "dep_compare": 30_000,
    "file_read":   20_000,
    "pr_diff":     40_000,
    "command_output": 8_000,
}
_CONTENT_CAP_DEFAULT = 12_000


def _tool_to_ev_type(name: str) -> str:
    if name in ("read_workspace_file",):
        return "file_read"
    if name in ("run_workspace_command", "run_command"):
        return "command_output"
    if name in ("fetch_pr_diff",):
        return "pr_diff"
    if name in ("resolve_dependency", "read_dependency_source", "list_dependency_files"):
        return "dep_compare"
    return "command_output"


def _source_from_inputs(name: str, inputs: dict) -> str:
    if name == "read_workspace_file":
        return inputs.get("path", "")
    if name in ("run_workspace_command", "run_command"):
        return inputs.get("command", "")[:120]
    if name == "fetch_pr_diff":
        return f"{inputs.get('repo','')}#{inputs.get('number','')}"
    if name == "read_dependency_source":
        return f"{inputs.get('lib','')}:{inputs.get('file_path','')}"
    if name == "resolve_dependency":
        return f"resolve:{inputs.get('lib','')}"
    if name == "list_dependency_files":
        return f"ls:{inputs.get('lib','')}"
    return name


def _result_to_str(result) -> str:
    if isinstance(result, dict):
        # Prefer human-readable content fields
        for key in ("content", "stdout", "diff", "text"):
            if key in result:
                val = result[key]
                if isinstance(val, str):
                    return val
        return json.dumps(result)
    return str(result)


class _EvidenceCaptureRunner:
    """Wraps any tool runner; every execute() call appends an Evidence record."""

    def __init__(self, inner):
        self._inner = inner
        self.evidence: list[Evidence] = []

    @property
    def definitions(self):
        return self._inner.definitions

    def execute(self, tool_name: str, inputs: dict):
        result = self._inner.execute(tool_name, inputs)
        content = _result_to_str(result)
        ev_type = _tool_to_ev_type(tool_name)
        cap = _CONTENT_CAPS.get(ev_type, _CONTENT_CAP_DEFAULT)
        self.evidence.append(Evidence(
            id=f"ev_{len(self.evidence)}",
            type=ev_type,
            source=_source_from_inputs(tool_name, inputs),
            content=content[:cap],
            truncated=len(content) > cap,
        ))
        return result


def _parse_final_json(content: str) -> dict:
    """Extract the JSON summary from the LLM's final message.

    Empty or non-JSON content is intentionally tolerated here — the
    EvidenceBundle is still useful without the trailing metadata dict.
    """
    try:
        return parse_llm_json(content, source="evidence_collector")
    except ValueError:
        return {}


class EvidenceCollectorAgent:
    """Stage 1 of the review_deep pipeline (merged with former ReviewPlanner).

    Reasons and collects evidence in one reactive run_with_tools loop,
    adapting when tool calls fail (old dep version missing, file not found, etc.).
    Every tool call is captured as an Evidence record by _EvidenceCaptureRunner.
    The LLM's final message returns only the metadata JSON
    (review_type, scope, questions_to_answer); evidence is the captured tool calls.
    """

    def run(self, task: dict, context: dict | None = None) -> EvidenceBundle:
        task_id = task.get("task_id", "unknown")
        workspace_path = task.get("workspace_path")

        base = ToolRunner(
            allowed_tools=CAPABILITY_MATRIX["evidence_collector"].tools()
        )
        inner_runner = (
            WorkspaceToolRunner(workspace_path, base_runner=base)
            if workspace_path else base
        )
        capture = _EvidenceCaptureRunner(inner_runner)

        user_content = self._build_user_message(task, context, workspace_path)

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]

        logger.info(f"[evidence_collector] Starting reactive collection for {task_id}")
        try:
            final = run_with_tools(
                messages,
                capture.definitions,
                capture,
                model=model_for("evidence_collector"),
                agent="evidence_collector",
                opts_override={
                    "max_budget_usd": CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_BUDGET_USD,
                    "max_turns": CLAUDE_CODE_EVIDENCE_COLLECTOR_MAX_TURNS,
                    "effort": CLAUDE_CODE_EVIDENCE_COLLECTOR_EFFORT,
                },
            )
        except Exception as e:
            logger.error(f"[evidence_collector] run_with_tools failed: {e}")
            final = "{}"

        meta = _parse_final_json(final)
        logger.info(
            f"[evidence_collector] Done for {task_id}: "
            f"{len(capture.evidence)} evidence items, "
            f"review_type={meta.get('review_type','?')}"
        )

        return EvidenceBundle(
            evidence=capture.evidence,
            notes=f"Reactive collection: {len(capture.evidence)} tool calls.",
            review_type=meta.get("review_type", "general"),
            scope=meta.get("scope", {}) or {},
            questions_to_answer=meta.get("questions_to_answer", []) or [],
        )

    def _build_user_message(self, task: dict, context: dict | None,
                            workspace_path: str | None) -> str:
        payload: dict = {"task": task}

        if context:
            prior_review = context.get("prior_review")
            prior_evidence = context.get("prior_evidence")
            if prior_review:
                payload["prior_review"] = {
                    "verdict": prior_review.get("verdict"),
                    "summary": prior_review.get("summary"),
                    "unresolved_questions": prior_review.get("unresolved_questions", []),
                    "suggested_followups": prior_review.get("suggested_followups", []),
                }
            if prior_evidence:
                bundle = prior_evidence.get("result", prior_evidence)
                payload["prior_evidence_sources"] = [
                    {"id": e.get("id"), "type": e.get("type"), "source": e.get("source")}
                    for e in (bundle.get("evidence") or [])
                ]

        user_content = json.dumps(payload)
        if workspace_path:
            user_content = (
                f"LOCAL WORKSPACE: {workspace_path}\n"
                "Start by reading go.mod (or equivalent), then fetch the PR diff, "
                "then investigate deeply.\n\n"
                + user_content
            )
        from utils.llm_parsing import format_steering_block
        from utils.repo_instructions import format_repo_instructions
        user_content += format_repo_instructions(task, workspace_path)
        user_content += format_steering_block(task)
        return user_content
