from __future__ import annotations
import logging
import re
from utils.retry import retry
from utils.original_code import names_failure
from utils.workspace import resolve_task_workspace
from utils.result_types import QAResult
from agents.qa.llm import run_qa_loop
from agents.coding.git_manager import commit_changes
from utils.workspace_tools import WorkspaceToolRunner, clip_output

logger = logging.getLogger(__name__)


class QAAgent:
    """Test-execution half of the QA pipeline.

    Drives an autonomous tool-use loop that explores the workspace, writes
    test files, runs them, and self-corrects any test-side failures before
    reporting the verdict. After a TestDesigner stage it implements that
    stage's test cases. Without one (the build pipelines) it designs its own,
    adding only what the coding agent's tests leave unproven.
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

        workspace, _ = resolve_task_workspace(task)
        # With given test cases the job is to report on the code as it is, old bugs
        # included; otherwise QA judges the task's change.
        runner = WorkspaceToolRunner(
            workspace, original_commit=None if test_cases else task.get("original_commit"))
        retest = {"previous_report": previous_report} if previous_report else {}

        if progress_callback:
            progress_callback("🧪 QA: starting test loop")

        result = retry(lambda: run_qa_loop(
            task, test_cases, code_analysis, workspace, runner,
            progress_callback=progress_callback, spec=spec, **retest,
        ))

        status = result.get("overall_status", "failed")
        summary = result.get("summary", "")
        results = full_results(result, test_cases)
        status, summary = settle_old_failures(
            status, summary, results, runner.original_output, task.get("description", ""))
        status, summary = settle_wrong_tests(status, summary, results)

        if progress_callback:
            icon = "✓" if status == "passed" else "✗"
            progress_callback(f"🧪 QA: {summary} {icon}")

        logger.info(f"QA {status} for {task_id}: {summary}")

        from utils import repo_checks
        from utils.workspace import has_uncommitted_changes
        if has_uncommitted_changes(workspace):      # QA's own tests go into the pull request too
            repo_checks.record(self._db, task_id, repo_checks.check(task, workspace))

        try:
            commit_changes(task_id, workspace, branch_name=task.get("agent_branch"),
                           task_description=task.get("description", ""),
                           message="test: add QA tests")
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
            coverage={"gaps": gaps} if (gaps := result.get("coverage_gaps")) else {},
        )


def full_results(report: dict, test_cases: list) -> list:
    """One result per test case, from QA's short report.

    QA lists passed cases by id only: writing a full record for each was about as
    long as the tests themselves. A case it doesn't mention is recorded as skipped,
    so it is never mistaken for a passed one.
    """
    command = report.get("command", "")
    results = [{"command": command, **r} if isinstance(r, dict) else r
               for r in report.get("results") or []]
    if report.get("overall_status") == "setup_failed":
        return results
    names = {str(c["case_id"]): c.get("scenario", "")
             for c in test_cases if isinstance(c, dict) and c.get("case_id")}
    seen = {str(r.get("test_id")) for r in results if isinstance(r, dict)}
    for case_id in map(str, report.get("passed") or []):
        if case_id not in seen:
            seen.add(case_id)
            results.append({"test_id": case_id, "name": names.get(case_id, ""),
                            "status": "passed", "command": command})
    missing = [c for c in names if c not in seen]
    if missing:
        logger.warning(f"QA did not report on {len(missing)} test case(s): {missing[:20]}")
    return results + [{"test_id": c, "name": names[c], "status": "skipped",
                       "skip_reason": "not reported by QA"} for c in missing]


def settle_old_failures(status: str, summary: str, results: list,
                        original_output: list[str], description: str) -> tuple[str, str]:
    """Don't send code back to coding for tests that failed before the task.

    QA's word isn't enough: the test must be reported as failed in the output of a
    run on the original code. A test the task names is never excused.
    """
    if status != "failed":
        return status, summary
    failing = [r for r in results
               if isinstance(r, dict) and r.get("status") in ("failed", "error")]
    old = []
    for r in failing:
        if str(r.get("failure_cause", "")).strip().lower() != "pre_existing":
            continue
        test = str(r.get("test_id") or r.get("name") or "").strip()
        bare = re.split(r"::|\.", test.split("[")[0])[-1]      # without file, class, parameters
        named = bare and re.search(rf"(?<!\w){re.escape(bare)}(?!\w)", description)
        if not named and any(names_failure(out, test) for out in original_output):
            old.append((test, r))
        else:
            logger.info(f"QA: not accepting that {test!r} failed before the task")
    if not old:
        return status, summary
    for _, r in old:
        r["status"] = "skipped"
        r["skip_reason"] = "already failed before this task"
    names = ", ".join(t for t, _ in old[:10]) + (", ..." if len(old) > 10 else "")
    logger.info(f"QA: {len(old)} failing test(s) already failed before the task: {names}")
    return ("passed" if len(old) == len(failing) else status,
            f"{summary} ({len(old)} test(s) already failed before this task: {names})")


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

    return "\n".join(lines)
