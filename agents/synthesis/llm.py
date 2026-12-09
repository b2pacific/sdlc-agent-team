from __future__ import annotations
"""
Synthesis LLM — generates a structured daily briefing from aggregated context.
"""
import json
import logging

from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for
from utils.result_types import BriefingResult, BriefingSection

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = """You are a personal advisor generating a concise daily briefing.

You receive aggregated data from multiple sources: tasks, emails, calendar events,
monitor alerts, memory insights, and notes. Synthesise all of this into a clear,
actionable briefing with the following sections (only include sections that have content):

1. **Priorities** — top 3-5 actions the user should take today (concrete and specific)
2. **Tasks** — notable pending, active, and recently completed tasks
3. **Communications** — important emails or calendar events
4. **Alerts** — proactive monitor alerts that require attention
5. **Insights** — patterns or learnings from the agent memory

Rules:
- Be concise: 3-7 bullet points per section maximum
- Lead with the most important items
- Use plain language, no jargon
- If a section has no meaningful content, omit it entirely

Return STRICT JSON only:
{
  "sections": [
    {"heading": "Priorities", "items": ["...", ...]},
    {"heading": "Tasks", "items": ["...", ...]},
    ...
  ],
  "priorities": ["top priority 1", "top priority 2", ...],
  "summary": "One sentence overview of today."
}
"""


def generate_briefing(data: dict) -> BriefingResult:
    """
    data keys:
      tasks            list of task dicts
      memory_insights  list of memory content strings
      calendar         list of event dicts or summary string
      emails           list of email dicts or summary string
      alerts           list of alert dicts
      knowledge_notes  optional extra context string
    """
    user_content = json.dumps(data, default=str, indent=2)

    raw = call_llm(
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        model=model_for("synthesis"),
        agent="synthesis",
    )

    try:
        parsed = parse_llm_json(raw, source="synthesis")
    except ValueError as e:
        logger.error(f"Briefing JSON parse failed: {e}")
        snippet = (raw or "")[:500]
        return BriefingResult(
            sections=[BriefingSection(heading="Summary", items=[snippet])],
            priorities=[],
            summary="Briefing generation encountered a formatting issue.",
        )

    sections = [
        BriefingSection(heading=s["heading"], items=s.get("items", []))
        for s in parsed.get("sections", [])
    ]
    return BriefingResult(
        sections=sections,
        priorities=parsed.get("priorities", []),
        summary=parsed.get("summary", ""),
    )
