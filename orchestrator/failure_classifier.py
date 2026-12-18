"""Per-exception retry strategy for the pipeline executor.

The executor used to treat every stage exception identically: increment
``retry_count``, jump back, repeat — even when the exception class said
the retry couldn't possibly help (e.g. ``LlmCircuitOpen``, or repeated
``LlmEmptyResponseError`` after the coding-agent salvage path already
fired). That burns the retry budget on infrastructure problems and
hides genuine signal in the task log.

This module routes each known SDK exception class to a strategy. The
executor consults the strategy in its ``except`` block.

Class-name introspection (rather than ``isinstance``) is intentional and
mirrors ``utils/retry.py:22-29`` — avoids a circular import from
``orchestrator/`` back into ``utils/llm_client``.
"""
from __future__ import annotations

from enum import Enum
from typing import Tuple


class StageTimeoutError(Exception):
    """Raised by the executor when a stage exceeds its wall-clock budget.

    Turns an unbounded hang (a wedged LLM call / tool loop) into a normal,
    classifiable stage failure that flows through the retry/escalation path
    instead of blocking the worker thread forever.
    """


class FailureKind(Enum):
    ABORT = "abort"                       # circuit open, programming error
    RETRY = "retry"                       # normal agent failure
    RETRY_WITH_BACKOFF = "retry_backoff"  # rate limit
    RETRY_ONCE_THEN_ABORT = "retry_once"  # truncation/empty after Layer-1 salvage


# Default backoff for rate-limit retries (matches utils/retry.py:50).
_RATE_LIMIT_BACKOFF_SEC = 15.0


def classify_stage_failure(exc: Exception) -> Tuple[FailureKind, float]:
    """Return ``(kind, backoff_seconds)`` for *exc*.

    Unknown exceptions default to ``RETRY`` with zero backoff — the
    executor's existing retry path handles them.
    """
    name = type(exc).__name__

    if name in ("LlmCircuitOpen", "LlmAuthError"):
        return FailureKind.ABORT, 0.0

    if name == "LlmUsageLimitError":
        # Handled before classification by the executor (task re-queued to
        # resume after the reset); never burn retries on it.
        return FailureKind.ABORT, 0.0

    if name == "LlmRateLimitError":
        return FailureKind.RETRY_WITH_BACKOFF, _RATE_LIMIT_BACKOFF_SEC

    # Output-truncation / stalled-stream classes. The coding agent's
    # outcome resolver already tries to salvage these before they reach
    # the executor; seeing them here means the salvage path declined
    # (workspace was empty, etc.). One more retry is reasonable, but
    # repeating indefinitely just bloats the prompt.
    if name in (
        "LlmEmptyResponseError",
        "LlmIdleTimeoutError",
        "LlmTimeoutError",
        "LlmFirstMessageTimeoutError",
        "StageTimeoutError",
    ):
        return FailureKind.RETRY_ONCE_THEN_ABORT, 0.0

    return FailureKind.RETRY, 0.0
