"""Stage-failure predicates for the pipeline executor.

Mirrors the shape of :mod:`orchestrator.skip_predicates`. A predicate
inspects a single stage result and returns True iff the pipeline should
treat this run as a failure — i.e. trigger the stage's `on_failure` jump
(or terminate the pipeline as failed when there is no jump).

Separation of concerns
----------------------
The agent registry's `is_failure` answers the *agent-level* question:
"did the agent fail to produce a valid result?" That should be True only
on exceptions, missing output, or malformed output — never on a
well-formed answer the agent was asked to give.

Whether a particular well-formed answer should be retried or routed to
recovery is a *pipeline-policy* question that varies by template. A
reviewer verdict of `changes_requested` is a replan trigger in
`full_sdlc` but the terminal output in `review_only`. QA reporting
failing tests is a debugger trigger in `full_sdlc` / `build_and_test`
but the terminal output in `qa_only`.

Pipelines opt into a policy by setting `PipelineStage.failure_predicate`
to one of the names here. The executor consults the predicate first and
falls back to the agent registry's `is_failure` when no predicate is
attached.
"""

from __future__ import annotations

from typing import Callable

from utils.result_types import ReviewResult, QAResult, VerificationResult, ResearchResult


_BLOCKING_SEVERITIES = ("critical", "major")


def _has_blocking_findings(result: ReviewResult) -> bool:
    """True if any finding is critical/major (dict or Finding model)."""
    for f in result.findings:
        sev = f.get("severity") if isinstance(f, dict) else getattr(f, "severity", None)
        if sev in _BLOCKING_SEVERITIES:
            return True
    return False


def reviewer_verdict_not_approved(result) -> bool:
    """True when the review is genuinely *blocking* — the reviewer failed to
    run (verdict ``blocked``) OR it raised at least one critical/major finding.

    A non-`approved` verdict that carries only minor/suggestion findings is
    advisory: it must NOT trigger a replan loop or dead-end code that the
    downstream objective gates (QA + verifier) will vet. Severity gating used
    to live only in the reviewer prompt prose; it is now enforced in code so a
    reviewer nit can't block correct code. Matches the `format_feedback`
    contract (agents/reviewer/agent.py), which only forwards critical/major to
    the coding agent — so a minor-only rejection gave coding nothing to act on
    yet still blocked the pipeline.
    """
    if not isinstance(result, ReviewResult):
        return False
    if result.verdict == "blocked":
        return True
    return _has_blocking_findings(result)


def qa_overall_status_not_passed(result) -> bool:
    """True when QA returned a well-formed report whose overall status
    isn't `passed`. Used by pipelines that want failing tests to trigger
    the debugger (e.g. `full_sdlc`, `build_and_test`).
    """
    return isinstance(result, QAResult) and result.overall_status != "passed"


def verifier_unmet(result) -> bool:
    """True when the verifier returned a well-formed result whose verdict isn't
    `verified` (i.e. some acceptance criterion is unmet or an independent oracle
    failed). Routes back to coding to close the gap, then escalates on
    exhaustion.
    """
    return isinstance(result, VerificationResult) and result.verdict != "verified"


def research_result_empty(result) -> bool:
    """True when a research result has no substance — no insights AND no sources.

    Defense-in-depth for the deep pipeline: an empty/degraded result must not
    ship as `completed`. Combined with the boot-time registry invariant (which
    makes an unwired research agent a startup crash), this ensures a deep task
    either returns real content or fails loudly.
    """
    return (isinstance(result, ResearchResult)
            and not result.insights and not result.sources)


def delivery_ci_failed(result) -> bool:
    """True when the draft PR's CI failed: route the failing logs back to coding.

    Only a CI failure is retryable by coding. Push / PR-creation errors are
    status="error" (a credentials or permissions problem for a human).
    """
    from utils.result_types import DeliveryResult
    return isinstance(result, DeliveryResult) and result.ci_status == "failed"


FAILURE_PREDICATES: dict[str, Callable] = {
    "delivery_ci_failed": delivery_ci_failed,
    "reviewer_verdict_not_approved": reviewer_verdict_not_approved,
    "qa_overall_status_not_passed": qa_overall_status_not_passed,
    "verifier_unmet": verifier_unmet,
    "research_result_empty": research_result_empty,
}
