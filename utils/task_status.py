"""Single source of truth for all task status strings.

Use these constants instead of bare string literals so that a new status is
a one-file change and grep/IDE rename works everywhere.
"""
from __future__ import annotations
from enum import Enum


class TaskStatus(str, Enum):
    """String enum compatible with Python 3.9+.

    Members compare equal to their string values so existing code that does
    ``status == "completed"`` or ``status in {"completed", "qa_passed"}``
    continues to work without changes.
    """
    # Terminal — success
    QA_PASSED   = "qa_passed"
    COMPLETED   = "completed"

    # Terminal — failure
    FAILED      = "failed"
    QA_EXHAUSTED = "qa_exhausted"
    CANCELLED   = "cancelled"   # user cancel via the task inbox

    # Paused — awaiting a human answer (WS4 escalation). Deliberately NOT in
    # TERMINAL_STATUSES (dependents keep waiting) nor IN_PROGRESS_STATUSES (the
    # orphan sweep must not reset a task legitimately blocked on a person).
    NEEDS_INPUT = "needs_input"

    # In-progress (mid-flight)
    PENDING             = "pending"
    DECOMPOSING         = "decomposing"
    SCOUTING_CONTEXT    = "scouting_context"
    SPEC_GENERATION     = "spec_generation"
    PLANNING            = "planning"
    BUILDING            = "building"
    REVIEWING           = "reviewing"
    DESIGNING_TESTS     = "designing_tests"
    QA_RUNNING          = "qa_running"
    VERIFYING           = "verifying"
    DEBUGGING           = "debugging"
    RESEARCHING         = "researching"
    BRIEFING            = "briefing"
    KNOWLEDGE_INGESTING = "knowledge_ingesting"
    KNOWLEDGE_QUERYING  = "knowledge_querying"
    REGISTERING_MONITOR = "registering_monitor"
    REVIEW_PLANNING     = "review_planning"
    EVIDENCE_COLLECTING = "evidence_collecting"
    MANAGING_PRODUCTIVITY = "managing_productivity"
    CREATING_CONTENT    = "creating_content"


# Convenience subsets used by deps_satisfied, orphan sweep, etc.

TERMINAL_STATUSES: frozenset[str] = frozenset([
    TaskStatus.QA_PASSED,
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.QA_EXHAUSTED,
])

SUCCESS_TERMINAL_STATUSES: frozenset[str] = frozenset([
    TaskStatus.QA_PASSED,
    TaskStatus.COMPLETED,
])

# A dependency that ends in one of these can never be satisfied: its dependents
# are failed (transitively) instead of running on top of broken or missing work.
FAILURE_TERMINAL_STATUSES: frozenset[str] = frozenset([
    TaskStatus.FAILED,
    TaskStatus.QA_EXHAUSTED,
    TaskStatus.CANCELLED,
])

IN_PROGRESS_STATUSES: frozenset[str] = frozenset([
    TaskStatus.DECOMPOSING,
    TaskStatus.SCOUTING_CONTEXT,
    TaskStatus.SPEC_GENERATION,
    TaskStatus.PLANNING,
    TaskStatus.BUILDING,
    TaskStatus.REVIEWING,
    TaskStatus.DESIGNING_TESTS,
    TaskStatus.QA_RUNNING,
    TaskStatus.VERIFYING,
    TaskStatus.DEBUGGING,
    TaskStatus.RESEARCHING,
    TaskStatus.BRIEFING,
    TaskStatus.KNOWLEDGE_INGESTING,
    TaskStatus.KNOWLEDGE_QUERYING,
    TaskStatus.REGISTERING_MONITOR,
    TaskStatus.REVIEW_PLANNING,
    TaskStatus.EVIDENCE_COLLECTING,
    TaskStatus.MANAGING_PRODUCTIVITY,
    TaskStatus.CREATING_CONTENT,
])
