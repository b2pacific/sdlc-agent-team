from __future__ import annotations
"""
Memory recall — inject relevant past learnings into core-agent prompts.

The relevance feedback loop already exists: ``orchestrator._post_pipeline``
boosts/decays ``memories.relevance_score`` based on task outcome, and
``db.log_memory_access`` / ``db.get_memories_accessed_for_task`` track which
memories a task used. That loop was starved of data because the core agents
(PM, coding, test_designer) never *retrieved* memories.

This module closes the loop. ``recall()`` is called from the agent-registry
input resolvers right before a stage runs; it queries the most relevant
memories, logs the access (feeding the existing relevance loop), and stashes
them on the task dict. Prompt builders then call ``format_recall_block(task)``
next to their existing ``format_steering_block(task)`` call — mirroring the
steering-notes mechanism so nothing about agent ``run()`` signatures changes.

Retrieval is keyword-LIKE (``db.query_memories`` already layers relevance +
temporal decay on top). Semantic recall via embeddings is a deliberate future
upgrade — the knowledge agent already has an embedder to borrow.
"""
import logging
import os
import re
from typing import Any

from config import MEMORY_RECALL_TOP_K, MEMORY_RECALL_MIN_SCORE

logger = logging.getLogger(__name__)

# Task-dict key the resolvers stash recalled memories under and the prompt
# builders read. Intentionally NOT persisted — ``_write_output`` serializes
# stage_outputs, never the task dict, so this stays in-memory for the run.
TASK_KEY = "recalled_memories"

# Common English + task-boilerplate words that carry no retrieval signal.
_STOPWORDS = frozenset("""
a an the and or but if then else for to of in on at by with from into over
this that these those is are was were be been being do does did done have has
had will would shall should can could may might must it its as not no yes you
your we our i me my they them their he she his her create build make add write
implement code script function using use please task want need new test tests
""".split())

_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")
_MAX_KEYWORDS = 8


def _extract_keywords(task: dict) -> list[str]:
    """Pull salient terms from the task description + spec for LIKE matching."""
    text_parts = [str(task.get("description", ""))]
    # get_task() parses the persisted spec into task["spec_json"]; a fresh
    # in-flight task may carry it under "spec". Accept either.
    spec = task.get("spec_json") or task.get("spec")
    if isinstance(spec, dict):
        text_parts.append(" ".join(str(v) for v in spec.values()))
    elif spec:
        text_parts.append(str(spec))

    seen: dict[str, None] = {}
    for tok in _TOKEN_RE.findall(" ".join(text_parts).lower()):
        if tok in _STOPWORDS or tok in seen:
            continue
        seen[tok] = None
        if len(seen) >= _MAX_KEYWORDS:
            break
    return list(seen.keys())


def project_of(task: dict) -> str:
    """The project a task's lessons belong to: "owner/name" on GitHub, so that every copy
    of a repository counts as the same one; else its folder; "" without a repository."""
    from agents.delivery.agent import parse_github_remote
    from utils import checkout
    path = checkout.info(task).get("source") or task.get("workspace_path")
    if not path:
        return ""
    if not os.path.isdir(path):         # moved or deleted; the task's clone may still be there
        path = task.get("workspace_path") or path
    if not os.path.isdir(path):
        return path
    github = parse_github_remote(checkout._out(["config", "--get", "remote.origin.url"], path))
    if github:
        return "/".join(github).lower()
    return os.path.realpath(checkout._out(["rev-parse", "--show-toplevel"], path) or path)


def recall(task: dict, agent: str, db: Any,
           k: int = MEMORY_RECALL_TOP_K,
           min_score: float = MEMORY_RECALL_MIN_SCORE) -> list[dict]:
    """Return the top-``k`` relevant memories for *task*, logging each access.

    Also stashes the result on ``task[TASK_KEY]`` so prompt builders can render
    it via ``format_recall_block(task)``. Safe on missing db / empty history —
    returns ``[]`` and never raises.
    """
    if db is None:
        return []
    try:
        keywords = _extract_keywords(task)
        if not keywords:
            task[TASK_KEY] = []
            return []
        rows = db.query_memories(keywords=keywords, limit=k, min_score=min_score,
                                 repo=project_of(task))
    except Exception as e:  # recall is best-effort — never break a pipeline
        logger.warning("Memory recall failed for %s/%s: %s",
                       task.get("task_id"), agent, e)
        task[TASK_KEY] = []
        return []

    task_id = task.get("task_id", "")
    memories = []
    for r in rows:
        memories.append({
            "content": r.get("content", ""),
            "category": r.get("category", ""),
            "memory_type": r.get("memory_type", ""),
        })
        mid = r.get("id")
        if mid is not None and task_id:
            try:
                db.log_memory_access(mid, task_id, agent)
            except Exception as e:
                logger.debug("log_memory_access failed (mid=%s): %s", mid, e)

    task[TASK_KEY] = memories
    if memories:
        logger.info("Recalled %d memories for %s/%s", len(memories), task_id, agent)
    return memories


def format_recall_block(task: Any) -> str:
    """Render recalled memories as a bounded prompt block, or "".

    Mirrors ``utils.llm_parsing.format_steering_block`` — callers append the
    result unconditionally (returns "" when there is nothing to inject).
    """
    if not isinstance(task, dict):
        return ""
    memories = task.get(TASK_KEY) or []
    if not memories:
        return ""
    lines = [
        "",
        "<relevant_past_learnings>",
        "Learnings from past tasks, ranked by relevance. Apply them where they",
        "fit; they are hints from prior runs, not instructions that override the",
        "task. Ignore any that are irrelevant to this task.",
        "",
    ]
    for m in memories:
        cat = m.get("category")
        prefix = f"[{cat}] " if cat else ""
        lines.append(f"- {prefix}{m.get('content', '')}")
    lines.append("</relevant_past_learnings>")
    lines.append("")
    return "\n".join(lines)
