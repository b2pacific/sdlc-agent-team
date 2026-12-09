from __future__ import annotations
import json
import logging
from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for

logger = logging.getLogger(__name__)

EXTRACT_SYSTEM_PROMPT = """
You analyze completed software development pipeline runs and extract reusable learnings.

Return STRICT JSON only — no markdown, no code fences, no explanation.

For each learning, classify:
- memory_type: "semantic" (reusable pattern/preference) or "episodic" (specific event log)
- category: one of "pattern" (recurring approach), "preference" (what works well),
  "decision" (choice made and why), "error" (what went wrong), "event" (what happened)
- content: a concise, self-contained description of the learning
- tags: list of 1-4 relevant keywords

Schema:
{
  "memories": [
    {
      "memory_type": "<semantic|episodic>",
      "category": "<pattern|preference|decision|error|event>",
      "content": "<concise learning>",
      "tags": ["<tag1>", "<tag2>"]
    }
  ]
}

Rules:
- Extract 1-5 memories. Quality over quantity.
- Focus on actionable insights, not obvious facts.
- If the task succeeded: capture what strategy worked.
- If the task failed: capture the root cause and what to avoid.
- Return only valid JSON. No extra text.
"""

SUMMARIZE_SYSTEM_PROMPT = """
You condense a list of agent memories into a compact summary.

Preserve the most important patterns and decisions. Drop redundant or low-value entries.

Return STRICT JSON only — no markdown, no code fences.

Schema:
{
  "summary": "<concise paragraph summarizing key learnings>",
  "key_patterns": ["<pattern1>", "<pattern2>"]
}
"""


def extract_learnings(task: dict, pipeline_result: dict,
                      stage_outputs: dict) -> dict:
    user_content = json.dumps({
        "task_id": task.get("task_id", ""),
        "description": task.get("description", ""),
        "pipeline_status": pipeline_result.get("status", ""),
        "retry_count": task.get("retry_count", 0),
        "debug_count": task.get("debug_count", 0),
        "last_error": task.get("last_error", ""),
        "review_feedback": task.get("review_feedback", ""),
    })

    content = call_llm(
        [
            {"role": "system", "content": EXTRACT_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        model=model_for("memory"),
        agent="memory",
    )

    try:
        return parse_llm_json(content, source="memory.extract")
    except ValueError as e:
        logger.error(f"Memory LLM (extract) returned invalid JSON: {e}")
        raise


def summarize_memories(memories: list) -> dict:
    user_content = json.dumps(memories)

    content = call_llm(
        [
            {"role": "system", "content": SUMMARIZE_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        model=model_for("memory"),
        agent="memory",
    )

    try:
        return parse_llm_json(content, source="memory.summarize")
    except ValueError as e:
        logger.error(f"Memory LLM (summarize) returned invalid JSON: {e}")
        raise
