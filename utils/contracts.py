from __future__ import annotations
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from utils.result_types import (
        SpecResult, ReviewResult, QAResult, ResearchResult,
    )

logger = logging.getLogger(__name__)

# Context keys each agent is permitted to receive.
# Any key not in this set is stripped before the context dict reaches the agent.
AGENT_ALLOWED_CONTEXT: dict[str, set[str]] = {
    "pm":         {"research"},
    "coding":     {"research", "memory"},
    "reviewer":   set(),
    "qa":         set(),
    "research":   set(),
    "memory":     set(),
    "reflection": set(),
    "scheduler":  set(),
    # Review-deep pipeline: evidence_collector receives prior review + evidence
    # on re-runs (chat.escalate_review) — injected by _evidence_collector_inputs.
    "evidence_collector":  {"prior_review", "prior_evidence"},
    "review_synthesizer":  set(),
}


def _build_expected_output_map():
    # Imported here to avoid circular imports at module load time.
    from utils.result_types import (
        SpecResult, ReviewResult, QAResult, ResearchResult,
        MemoryStoreResult, ReflectionResult, ScheduleResult, CodingResult,
    )
    return {
        "pm":         SpecResult,
        "coding":     CodingResult,
        "reviewer":   ReviewResult,
        "qa":         QAResult,
        "research":   ResearchResult,
        "memory":     MemoryStoreResult,
        "reflection": ReflectionResult,
        "scheduler":  ScheduleResult,
    }


def get_expected_output_type(agent_type: str):
    """Return the expected result class for the given agent type."""
    return _build_expected_output_map().get(agent_type)


def filter_context(agent_type: str, context: dict) -> tuple[dict, list[str]]:
    """Return (filtered_context, list_of_blocked_keys)."""
    allowed = AGENT_ALLOWED_CONTEXT.get(agent_type, set())
    filtered = {k: v for k, v in context.items() if k in allowed}
    blocked = [k for k in context if k not in allowed]
    if blocked:
        logger.warning(
            f"[contracts] Blocked context keys for agent '{agent_type}': {blocked}"
        )
    return filtered, blocked
