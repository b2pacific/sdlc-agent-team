from __future__ import annotations
import logging
from utils.retry import retry
from utils.workspace import resolve_task_workspace
from utils.result_types import QAResult
from agents.qa.llm import run_qa_loop
from agents.coding.git_manager import commit_changes
from utils.workspace_tools import WorkspaceToolRunner, clip_output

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
            progress_callback=None,
            spec: dict = None,
            previous_report: dict = None) -> QAResult:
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
        retest = {"previous_report": previous_report} if previous_report else {}

        if progress_callback:
            progress_callback("🧪 QA: starting test loop")

        result = retry(lambda: run_qa_loop(
            task, test_cases, code_analysis, workspace, runner,
            progress_callback=progress_callback, spec=spec, **retest,
        ))

        status = result.get("overall_status", "failed")
        summary = result.get("summary", "")
        results = result.get("results", []) or []
        status, summary = settle_wrong_tests(status, summary, results)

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
            results=results,
            test_cases=test_cases,
            code_analysis=code_analysis,
            assertion_review={},
            chunk_results=[],
            coverage=result.get("coverage", {}),
        )


def _is_wrong_test(r: dict) -> bool:
    """A failed result QA itself diagnosed as a bad test, backed by a spec quote.
    Without the quote it counts as a code failure: a bare claim isn't enough to
    stop correct-looking-but-wrong code from being questioned."""
    return (isinstance(r, dict)
            and r.get("status") in ("failed", "error")
            and str(r.get("failure_cause", "")).strip().lower() == "test"
            and bool(str(r.get("spec_reference", "")).strip()))


def settle_wrong_tests(status: str, summary: str, results: list) -> tuple[str, str]:
    """Don't send code back to coding for tests that contradict the spec.

    When every failing result is one QA marked as a wrong test (with the spec
    text that shows it), the code under test isn't what failed: those results
    become "skipped" and the run passes. The verifier still checks every
    criterion afterwards with its own independent tests, so a misjudgement here
    is caught there. Any real implementation failure leaves the verdict alone.
    Setup failures are never touched.
    """
    if status != "failed":
        return status, summary
    failing = [r for r in results
               if isinstance(r, dict) and r.get("status") in ("failed", "error")]
    if not failing or not all(_is_wrong_test(r) for r in failing):
        return status, summary
    for r in failing:
        r["status"] = "skipped"
        r["skip_reason"] = ("test contradicts the spec: "
                            + str(r.get("spec_reference", "")).strip()[:300])
    logger.info(f"QA: {len(failing)} failing test(s) contradict the spec; "
                f"not sending the code back for them")
    return "passed", (f"{summary} ({len(failing)} test(s) skipped as contradicting "
                      f"the spec; no implementation failures)")


def format_qa_feedback(qa_result: QAResult) -> str:
    lines = [f"QA FAILED: {qa_result.summary}"]
    failures = [r for r in qa_result.results
                if isinstance(r, dict) and r.get("status") in ("failed", "error")]
    if not failures:
        lines.append("No details of the failing tests were captured. Run the test suite.")
    for f in failures[:8]:
        name = " ".join(str(f[k]) for k in ("test_id", "name") if f.get(k))
        lines.append(f"\nFAILED: {name or 'unnamed test'}")
        if f.get("command"):
            lines.append(f"  command: {f['command']}")
        for key in ("error", "stdout", "stderr", "spec_reference"):
            if f.get(key):
                lines.append(f"  {key}: {clip_output(str(f[key]).strip(), 500)}")
    if len(failures) > 8:
        lines.append(f"\n... and {len(failures) - 8} more failing test(s)")
    if failures:
        lines.append("\nA failing test may itself be wrong. The task description decides: "
                     "if the test contradicts it, fix the test, not the code.")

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
