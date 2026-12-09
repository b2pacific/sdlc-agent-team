"""Inject the context_scout bundle into downstream agent prompts (Workstream D).

Mirrors utils/memory_recall: a resolver stashes the bundle onto the task dict,
and prompt builders render it via ``format_context_block`` — so no agent
``run()`` signature changes. The bundle comes from the scout stage's output
(``stage_outputs["context_scout"]``); when the scout didn't run (flag off, or a
non-scout pipeline) the block is empty and everything behaves as before.
"""
from __future__ import annotations

from typing import Any


def stash(task: dict, stage_outputs: dict | None) -> None:
    """Copy the scout bundle from stage_outputs onto the task dict, if present."""
    if not isinstance(task, dict) or not stage_outputs:
        return
    bundle = stage_outputs.get("context_scout")
    if bundle is not None:
        task["context_bundle"] = bundle


def format_context_block(task: Any) -> str:
    """Render a bounded 'Context gathered before this task' block, or ''."""
    if not isinstance(task, dict):
        return ""
    bundle = task.get("context_bundle")
    if bundle is None:
        return ""

    summary = getattr(bundle, "summary", "") or ""
    repos = getattr(bundle, "located_repos", None) or []
    key_files = getattr(bundle, "key_files", None) or []
    docs = getattr(bundle, "external_docs", None) or []
    questions = getattr(bundle, "open_questions", None) or []

    if not (summary or repos or key_files or docs or questions):
        return ""

    lines = ["## Context gathered before this task (by the context scout)"]
    if summary:
        lines.append(summary)
    for r in repos[:5]:
        name = getattr(r, "name", "") or ""
        path = getattr(r, "path", "") or ""
        lines.append(f"- repo: {name} @ {path}".rstrip(" @"))
    for f in key_files[:10]:
        lines.append(f"- key file: {f}")
    for d in docs[:5]:
        lines.append(f"- doc: {d}")
    if questions:
        lines.append("Open questions the scout could not resolve (do not re-ask "
                     "the user unless truly blocked):")
        for q in questions[:5]:
            lines.append(f"  - {q}")
    return "\n".join(lines)
