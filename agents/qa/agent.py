from __future__ import annotations
import logging
from utils.retry import retry
from utils.workspace import resolve_task_workspace
from utils.result_types import QAResult
from agents.qa.llm import run_qa_loop
from agents.coding.git_manager import commit_changes
from utils.workspace_tools import WorkspaceToolRunner

logger = logging.getLogger(__name__)


class QAAgent:
    """Test-execution half of the QA pipeline.

    Takes structured test cases + code analysis from the upstream
    TestDesigner agent, drives an autonomous tool-use loop that explores
    the workspace, writes test files, runs them, and self-corrects any
    test-side failures before reporting the verdict.
    """

    def __init__(self, db=None):
        self._db = db

    def run(self, task: dict, plan_steps: list,
            test_cases: list = None,
            code_analysis: dict = None,
            context: dict = None,
            progress_callback=None) -> QAResult:
        task_id = task["task_id"]
        logger.info(f"Running QA for {task_id}")

        test_cases = test_cases or []
        code_analysis = code_analysis or {}

        if not test_cases:
            logger.error(
                f"[{task_id}] QA invoked with no test_cases — TestDesigner "
                f"must run before QA. Marking failed."
            )
            return QAResult(
                overall_status="failed",
                test_strategy="",
                summary="No test cases supplied to QA (test_designer stage missing).",
                results=[],
                test_cases=[],
                code_analysis=code_analysis,
                assertion_review={},
                chunk_results=[],
                coverage={},
            )

        workspace, _ = resolve_task_workspace(task)
        runner = WorkspaceToolRunner(workspace)

        if progress_callback:
            progress_callback("🧪 QA: starting test loop")

        result = retry(lambda: run_qa_loop(
            task, test_cases, code_analysis, workspace, runner,
            progress_callback=progress_callback,
        ))

        status = result.get("overall_status", "failed")
        summary = result.get("summary", "")

        if progress_callback:
            icon = "✓" if status == "passed" else "✗"
            progress_callback(f"🧪 QA: {summary} {icon}")

        logger.info(f"QA {status} for {task_id}: {summary}")

        try:
            commit_changes(task_id, workspace, branch_name=task.get("agent_branch"),
                           task_description=task.get("description", ""))
        except Exception as e:
            logger.warning(f"{task_id}: QA commit failed (non-fatal): {e}")

        return QAResult(
            overall_status=status,
            test_strategy=result.get("test_strategy", ""),
            summary=summary,
            results=result.get("results", []),
            test_cases=test_cases,
            code_analysis=code_analysis,
            assertion_review={},
            chunk_results=[],
            coverage=result.get("coverage", {}),
        )


def format_qa_feedback(qa_result: QAResult) -> str:
    failures = [r for r in qa_result.results if r.get("status") in ("failed", "error")]
    if not failures:
        return "Tests failed (no details captured)."

    lines = [f"Test strategy: {qa_result.test_strategy}", ""]
    for f in failures:
        cmd = f.get("command", f.get("name", "unknown test"))
        lines.append(f"FAILED: {cmd}")
        if f.get("stdout"):
            lines.append(f"  stdout: {f['stdout'].strip()[:500]}")
        if f.get("stderr"):
            lines.append(f"  stderr: {f['stderr'].strip()[:500]}")
        if f.get("error"):
            lines.append(f"  error: {f['error'][:500]}")

    coverage = qa_result.coverage
    if coverage and coverage.get("summary"):
        s = coverage["summary"]
        lines.append("")
        lines.append(f"Coverage: {s.get('coverage_percentage', '?')}% "
                     f"({s.get('fully_covered', 0)} fully, "
                     f"{s.get('partially_covered', 0)} partial, "
                     f"{s.get('not_covered', 0)} uncovered "
                     f"out of {s.get('total_surfaces', '?')} surfaces)")

    return "\n".join(lines)
