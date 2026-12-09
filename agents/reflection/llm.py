from __future__ import annotations
import json
import logging
from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """
You analyze the history of completed and failed software development tasks to detect patterns and suggest improvements.

Look for:
- Recurring failure patterns (same type of error across multiple tasks)
- Successful strategies that should be repeated
- Inefficiencies in the pipeline (unnecessary retries, common reviewer rejections)
- Root causes of failures (not symptoms)

Return STRICT JSON only — no markdown, no code fences, no explanation.

Schema:
{
  "patterns_detected": [
    "<description of a recurring pattern>"
  ],
  "improvement_suggestions": [
    "<actionable suggestion to improve the pipeline>"
  ],
  "failure_analysis": [
    {
      "task_id": "<task_id>",
      "root_cause": "<what actually caused the failure>",
      "recommendation": "<what to do differently next time>"
    }
  ],
  "summary": "<1-2 sentence summary of key findings>"
}

Rules:
- patterns_detected: 0-5 patterns. Only include if there's clear evidence.
- improvement_suggestions: 0-5 concrete, actionable suggestions.
- failure_analysis: one entry per failed task in the input.
- summary: one concise sentence.
- Return only valid JSON. No extra text.
"""


def analyze_outcomes(tasks: list, builds: list, reviews: list,
                     qa_reports: list, debug_reports: list,
                     existing_memories: list = None) -> dict:
    user_content = json.dumps({
        "tasks": tasks,
        "builds": builds,
        "reviews": reviews,
        "qa_reports": qa_reports,
        "debug_reports": debug_reports,
        "existing_patterns": existing_memories or [],
    }, default=str)

    # Keep under ~40k chars to avoid token limits
    if len(user_content) > 40000:
        user_content = user_content[:40000] + "...(truncated)"

    content = call_llm(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        model=model_for("reflection"),
        agent="reflection",
    )

    try:
        return parse_llm_json(content, source="reflection")
    except ValueError as e:
        logger.error(f"Reflection LLM returned invalid JSON: {e}")
        raise
