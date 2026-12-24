"""
Resolves which LLM model a given agent should use.

Two tiers:
  - "smart": reasoning, judgment, multi-step synthesis
  - "fast":  mechanical, structured, bounded generation

Backend selection is driven by USE_CLAUDE_CODE (config). Per-agent overrides
let you pin a specific agent to any model regardless of tier.
"""
from __future__ import annotations

from config import (
    USE_CLAUDE_CODE,
    SMART_MODEL,
    FAST_MODEL,
    CLAUDE_CODE_SMART_MODEL,
    CLAUDE_CODE_FAST_MODEL,
    AGENT_MODEL_OVERRIDES,
    CLAUDE_CODE_AGENT_MODEL_OVERRIDES,
)

AGENT_TIERS: dict[str, str] = {
    # SMART — reasoning, judgment, multi-step synthesis
    "pm":                  "fast",
    "coding":              "smart",
    "reviewer":            "smart",
    "evidence_collector":  "smart",
    "review_synthesizer":  "smart",
    "test_designer":       "fast",
    "verifier":            "smart",
    "context_scout":       "smart",
    "decomposer":          "smart",
    "synthesis":           "smart",
    "reflection":          "smart",
    "chat":                "smart",
    # Comparison harness — reference uses smart (independent reasoner); comparator uses fast (structured diff)
    "reference_agent":     "smart",
    "comparator":          "fast",
    # FAST — mechanical, structured, bounded
    "router":              "fast",
    "commit_message":      "fast",
    "qa":                  "fast",
    "content":             "fast",
    "productivity":        "fast",
    "memory":              "fast",
    "knowledge":           "fast",
    "monitor":             "fast",
    "escalation":          "fast",
    "pr_followup":         "fast",      # does a PR comment ask for a change?
    # Tech-lead decider: answers the team's own escalations / questions —
    # judgment-heavy, so smart tier.
    "decider":             "smart",
    "research":            "fast",
    "research_investigator": "smart",
    "research_synthesizer":  "smart",
}


def model_for(agent: str) -> str:
    """Return the model name to use for ``agent``.

    Unknown agents default to the smart tier — safer to overpay than to silently
    downgrade a new agent's quality.
    """
    tier = AGENT_TIERS.get(agent, "smart")
    if USE_CLAUDE_CODE:
        return (
            CLAUDE_CODE_AGENT_MODEL_OVERRIDES.get(agent)
            or (CLAUDE_CODE_SMART_MODEL if tier == "smart" else CLAUDE_CODE_FAST_MODEL)
        )
    return (
        AGENT_MODEL_OVERRIDES.get(agent)
        or (SMART_MODEL if tier == "smart" else FAST_MODEL)
    )
