from __future__ import annotations
import logging
from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """
You are an AI research assistant for a software engineering team. Given a specific technical query, synthesize relevant knowledge and best practices.

Return STRICT JSON only — no markdown, no code fences, no explanation.

Schema:
{
  "insights": [
    "<specific, actionable insight relevant to the query>"
  ],
  "sources": [
    "<reference: library name, documentation section, RFC, or well-known resource>"
  ],
  "summary": "<1-2 sentence summary of the key finding>"
}

Rules:
- insights: 3-7 specific, actionable insights. Each should directly help with the query.
- sources: list relevant documentation, libraries, or standards (no URLs needed, just names).
- summary: one concise sentence capturing the most important finding.
- Focus on practical, correct information. Be specific about APIs, patterns, and gotchas.
- Concreteness: embed minimal code/config snippets for technical queries; name exact
  class/method/API names and config defaults; for "X vs Y" queries include a decision
  framework ("choose X when …, Y when …"). An accurate but generic answer is not enough.
- Return only valid JSON. No extra text.
"""


def query_research(query: str, task_context: str = "") -> dict:
    user_content = f"Query: {query}"
    if task_context:
        user_content += f"\n\nContext: {task_context}"

    content = call_llm(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        model=model_for("research"),
        agent="research",
    )

    try:
        return parse_llm_json(content, source="research")
    except ValueError as e:
        logger.error(f"Research LLM returned invalid JSON: {e}")
        raise
