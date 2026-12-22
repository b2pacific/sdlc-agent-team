"""Token prices, used only to estimate calls that never reported their cost.

The Claude SDK reports the exact cost of a call in its final message. A call
that is killed first (timeout, cancelled stage) reports nothing, so its spend
used to vanish from the task's total and from the cost ceiling. Those calls are
priced here from the token counts seen before they were killed.

USD per million tokens: (input, output, cache read). Cache writes cost 1.25x
input (5-minute cache) or 2x input (1-hour cache). Matched by prefix, longest
first. Source: https://platform.claude.com/docs/en/about-claude/pricing
"""
from __future__ import annotations

_PRICES: dict[str, tuple[float, float, float]] = {
    "claude-fable-5-2": (8.0, 40.0, 0.20),
    "claude-opus-5-6": (4.0, 20.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 0.50),
    "claude-opus-4-7": (5.0, 25.0, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 0.50),
    "claude-opus-4-5": (5.0, 25.0, 0.50),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-sonnet-4": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 0.10),
}


def estimate_cost(model: str, usage: dict) -> float | None:
    """Estimated USD for one message's *usage*, or None for an unknown model."""
    for prefix in sorted(_PRICES, key=len, reverse=True):
        if (model or "").startswith(prefix):
            inp, out, read = _PRICES[prefix]
            break
    else:
        return None
    writes = usage.get("cache_creation_input_tokens") or 0
    writes_1h = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    return (
        (usage.get("input_tokens") or 0) * inp
        + (usage.get("output_tokens") or 0) * out
        + (usage.get("cache_read_input_tokens") or 0) * read
        + max(0, writes - writes_1h) * inp * 1.25
        + writes_1h * inp * 2
    ) / 1_000_000
