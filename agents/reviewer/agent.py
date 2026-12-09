from __future__ import annotations
import logging
import re
from utils.retry import retry
from utils.workspace import read_workspace_files, resolve_task_workspace, git_touched_files
from utils.result_types import ReviewResult, CodeCitation
from utils.tool_runner import tool_runner
from agents.reviewer.llm import generate_review, generate_pr_review

logger = logging.getLogger(__name__)

# Max characters for the review body posted to GitHub
_MAX_BODY = 65536


def _parse_pr_ref(description: str):
    """Return (repo, number) from a task description, or (None, None)."""
    # https://github.com/owner/repo/pull/123
    m = re.search(
        r"github\.com/([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)/pull/(\d+)",
        description,
    )
    if m:
        return m.group(1), int(m.group(2))

    # "PR #123 in owner/repo" or "PR 123 for owner/repo"
    m = re.search(
        r"[Pp][Rr]\s*#?(\d+)\s+(?:in|for|of|from)\s+([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)",
        description,
    )
    if m:
        return m.group(2), int(m.group(1))

    return None, None


def _format_review_body(review: dict) -> str:
    lines = ["## AI Code Review\n"]
    lines.append(f"**Verdict:** {review.get('verdict', 'commented')}\n")
    lines.append(f"{review.get('summary', '')}\n")

    findings = review.get("findings", [])
    if findings:
        lines.append("\n### Findings\n")
        for f in findings:
            loc = f.get("file") or ""
            if f.get("line"):
                loc += f":{f['line']}"
            loc_str = f" `{loc}`" if loc else ""
            lines.append(
                f"- **[{f.get('severity', 'minor').upper()}]**{loc_str} "
                f"{f.get('issue', '')}  \n"
                f"  → {f.get('suggestion', '')}"
            )

    body = "\n".join(lines)
    return body[:_MAX_BODY]


def _parse_citations(review: dict, task_id: str) -> list[CodeCitation]:
    citations = []
    for c in review.get("citations") or []:
        try:
            citations.append(CodeCitation(**c))
        except Exception as exc:
            logger.warning(f"[{task_id}] Skipping malformed citation: {exc}")
    return citations


def _blocked_result(reason: str) -> ReviewResult:
    """Convert an LLM/tool failure into a blocked verdict.

    The pipeline executor's `_handle_failure` path treats a blocked
    verdict as a regular reviewer failure and loops back to coding for
    another attempt — much better than letting the exception propagate
    out and kill the task with no recovery.
    """
    return ReviewResult(
        verdict="blocked",
        summary=f"reviewer LLM call failed: {reason}",
        findings=[],
        citations=[],
    )


class ReviewerAgent:
    def run(self, task: dict, plan_steps: list, context: dict = None) -> ReviewResult:
        task_id = task["task_id"]
        description = task.get("description", "")
        logger.info(f"Reviewing {task_id}")

        repo, pr_number = _parse_pr_ref(description)
        if repo and pr_number:
            return self._review_pr(task, repo, pr_number)

        # Fallback: review files built in the workspace
        workspace, _ = resolve_task_workspace(task)
        workspace_files = read_workspace_files(workspace)

        original_commit = task.get("original_commit") if isinstance(task, dict) else None
        if original_commit and workspace:
            touched = git_touched_files(workspace, original_commit)
            if touched:
                filtered = {p: c for p, c in workspace_files.items() if p in touched}
                if filtered:
                    workspace_files = filtered

        plan = {"steps": plan_steps}

        try:
            review = retry(lambda: generate_review(task, plan, workspace_files))
        except (ValueError, RuntimeError) as exc:
            logger.warning(f"Reviewer LLM failed for {task_id}: {exc}")
            return _blocked_result(str(exc))

        verdict = review.get("verdict", "changes_requested")
        summary = review.get("summary", "")
        findings = review.get("findings", [])
        citations = _parse_citations(review, task_id)

        # Reconcile verdict with findings severity: a verdict string is the LLM's
        # self-report and can contradict its own findings. If critical/major
        # findings exist, the effective verdict cannot be "approved" (protects
        # every downstream consumer that reads .verdict, not just the predicate).
        has_blocking = any(
            (f.get("severity") if isinstance(f, dict) else getattr(f, "severity", None))
            in ("critical", "major")
            for f in findings
        )
        if has_blocking and verdict == "approved":
            logger.warning(
                f"[{task_id}] reviewer said 'approved' but has critical/major "
                f"findings — downgrading verdict to 'changes_requested'"
            )
            verdict = "changes_requested"

        logger.info(f"Review verdict for {task_id}: {verdict}")
        return ReviewResult(verdict=verdict, summary=summary, findings=findings, citations=citations)

    def _review_pr(self, task: dict, repo: str, pr_number: int) -> ReviewResult:
        logger.info(f"Fetching PR {repo}#{pr_number} for review")
        pr_data = tool_runner.execute("fetch_github_pr", {"repo": repo, "number": pr_number})
        if "error" in pr_data:
            return _blocked_result(f"could not fetch PR: {pr_data['error']}")

        pr_diff = tool_runner.fetch_pr_diff(repo, pr_number)

        try:
            review = retry(lambda: generate_pr_review(task, pr_data, pr_diff))
        except (ValueError, RuntimeError) as exc:
            logger.warning(
                f"Reviewer LLM failed for PR {repo}#{pr_number}: {exc}"
            )
            return _blocked_result(str(exc))

        verdict = review.get("verdict", "commented")
        summary = review.get("summary", "")
        findings = review.get("findings", [])
        citations = _parse_citations(review, task.get("task_id", ""))

        # Map internal verdict to gh flag
        gh_verdict = {
            "approved": "approve",
            "changes_requested": "request-changes",
        }.get(verdict, "comment")

        body = _format_review_body(review)
        result = tool_runner.post_pr_review(repo, pr_number, body, gh_verdict)
        logger.info(f"Posted review to {repo}#{pr_number}: verdict={verdict} posted={result.get('posted')}")

        return ReviewResult(verdict=verdict, summary=summary, findings=findings, citations=citations)

    @staticmethod
    def format_feedback(review_result: ReviewResult) -> str:
        critical_major = [
            f for f in review_result.findings
            if f.get("severity") in ("critical", "major")
        ]
        if not critical_major:
            return review_result.summary or "Changes requested (no details)."

        lines = [review_result.summary, ""]
        for f in critical_major:
            loc = f.get("file") or ""
            if f.get("line"):
                loc += f":{f['line']}"
            lines.append(f"[{f['severity'].upper()}] {loc} — {f['issue']} → {f['suggestion']}")
        return "\n".join(lines).strip()
