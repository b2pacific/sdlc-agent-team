"""Stage-skip predicates for the pipeline executor.

A predicate inspects prior stage outputs and returns True when the stage it is
attached to does not need to run for this particular task. The executor looks
the predicate up by name in `SKIP_PREDICATES` so that pipeline definitions
remain JSON-serialisable for the `pipelines` table.
"""

from __future__ import annotations

import os
from typing import Callable

from utils.workspace import FILE_EDIT_STEP_TYPES

_DOC_EXTENSIONS = {".md", ".rst", ".txt", ".adoc"}
_DOC_BASENAME_PREFIXES = (
    "readme",
    "license",
    "licence",
    "changelog",
    "code_of_conduct",
    "contributing",
    "authors",
    "notice",
)


def _is_doc_path(path: str) -> bool:
    if not path:
        return False
    norm = path.replace("\\", "/").lower()
    if "/docs/" in norm or norm.startswith("docs/"):
        return True
    base = os.path.basename(norm)
    _, ext = os.path.splitext(base)
    if ext in _DOC_EXTENSIONS:
        return True
    return any(base.startswith(p) for p in _DOC_BASENAME_PREFIXES)


def qa_unnecessary_for_docs_only(plan_steps, build_result, task) -> bool:
    """True iff every file-editing step in the plan targets a doc-only path.

    Returns False when there are no file-editing steps at all — a plan made up
    purely of `run_command` / `clone_repo` / `test` steps could touch anything,
    so we let QA run.
    """
    file_steps = [
        s for s in (plan_steps or [])
        if isinstance(s, dict) and s.get("type") in FILE_EDIT_STEP_TYPES
    ]
    if not file_steps:
        return False
    for step in file_steps:
        path = (step.get("inputs") or {}).get("path", "")
        if not _is_doc_path(path):
            return False
    return True


def delivery_requested(task) -> bool:
    """Opt-in: task metadata {"deliver": true}, a "Deliver: pr" line, or DELIVERY_DEFAULT."""
    import json
    import re
    from config import DELIVERY_DEFAULT
    if not isinstance(task, dict):
        return DELIVERY_DEFAULT
    meta = task.get("metadata_json")
    if isinstance(meta, str) and meta:
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = {}
    if isinstance(meta, dict) and "deliver" in meta:
        return bool(meta["deliver"])
    if re.search(r"(?im)^\s*deliver\s*:\s*(pr|yes|true)\s*$", task.get("description") or ""):
        return True
    return DELIVERY_DEFAULT


def delivery_not_requested(plan_steps, build_result, task) -> bool:
    return not delivery_requested(task)


SKIP_PREDICATES: dict[str, Callable] = {
    "qa_unnecessary_for_docs_only": qa_unnecessary_for_docs_only,
    "delivery_not_requested": delivery_not_requested,
}
