"""Shared defensive parser for JSON responses from LLM agents.

Centralises the empty-content / non-JSON handling that used to be
duplicated across every agent. Agents previously did a bare
``json.loads(content)`` and re-raised ``JSONDecodeError``; an empty
response (idle timeout, output-budget truncation, content filter)
produced the cryptic ``Expecting value: line 1 column 1 (char 0)``
which then bubbled out of ``retry()`` and killed the pipeline before
the per-stage retry path could engage.

This helper raises ``ValueError`` instead, with a message that names
the source agent and includes a snippet of the offending content.
``retry()`` still retries on the same exception type, but if all
attempts return empty/garbage the caller now gets an actionable error.

Also exposes ``format_steering_block`` — the canonical way for an agent
prompt builder to surface user-posted steering notes from
``task["steering_notes"]`` (populated by the pipeline executor before
each stage).
"""
from __future__ import annotations
import json
import re
from typing import Any


_FENCE_OPEN = re.compile(r"^```(?:json)?\s*")
_FENCE_CLOSE = re.compile(r"\s*```$")


def parse_llm_json(content: str, *, source: str = "model") -> dict:
    """Parse an LLM response that should contain a single JSON object.

    Strips surrounding whitespace and markdown code fences, then locates
    the first ``{`` (models sometimes prepend prose despite a
    "JSON only" instruction). Raises ``ValueError`` on empty content or
    non-JSON output — never the raw ``json.JSONDecodeError``.

    ``source`` is included in error messages so the failing agent is
    obvious in logs and in ``last_error`` rows in the tasks table.
    """
    if content is None:
        raise ValueError(f"empty response from {source} (None)")
    content = content.strip()
    if not content:
        raise ValueError(f"empty response from {source} (possible idle timeout)")
    content = _FENCE_OPEN.sub("", content)
    content = _FENCE_CLOSE.sub("", content).strip()
    if not content:
        raise ValueError(f"empty response from {source} after stripping code fences")
    brace_idx = content.find("{")
    bracket_idx = content.find("[")
    # Pick whichever JSON opener comes first (skipping -1 = not found)
    candidates = [i for i in (brace_idx, bracket_idx) if i >= 0]
    start = min(candidates) if candidates else -1
    if start > 0:
        content = content[start:]
    try:
        return json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"non-JSON response from {source}: {content[:200]!r}"
        ) from exc


# ---------------------------------------------------------------------------
# Lenient parser — coding agent ONLY.
#
# WARNING: do not use this from agents whose only source of truth is the LLM
# response. It exists because the coding agent has an independent ground
# truth (workspace state, tool-call log) it can cross-check against. Without
# that cross-check, accepting partial JSON as "partial success" silently
# masks real model failures elsewhere.
# ---------------------------------------------------------------------------


_SUCCESS_RE = re.compile(r'"success"\s*:\s*(true|false)', re.IGNORECASE)
_SUMMARY_RE = re.compile(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)("|$)', re.DOTALL)


def _strip_fences(content: str) -> str:
    content = content.strip()
    content = _FENCE_OPEN.sub("", content)
    content = _FENCE_CLOSE.sub("", content).strip()
    return content


def _balance_braces(content: str) -> str:
    """Best-effort: close an open string then unbalanced braces.

    Walks the prefix tracking whether we're inside a string. Appends a
    closing quote if mid-string, then appends ``}`` until brace count
    returns to zero. Doesn't attempt to fix invalid escape sequences —
    those still raise on the retry, and the caller falls through to the
    regex path.
    """
    in_string = False
    escape = False
    brace_depth = 0
    for ch in content:
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
    repaired = content
    if in_string:
        repaired += '"'
    if brace_depth > 0:
        repaired += "}" * brace_depth
    return repaired


def parse_llm_json_lenient(content: str, *, source: str = "model") -> tuple[dict, bool]:
    """Parse a possibly-truncated LLM JSON response.

    Returns ``(parsed_dict, was_truncated)``.

    Never raises. ``was_truncated`` is ``True`` whenever any recovery path
    was used (auto-brace-close or regex-extraction); the caller should
    treat the dict as informational and combine it with independent
    ground truth before deciding success.

    The empty/no-recovery case returns ``({}, True)`` so the caller can
    distinguish "model said nothing" from "model emitted clean JSON".

    See module-level WARNING — coding agent only.
    """
    if content is None:
        return {}, True

    stripped = _strip_fences(content)
    if not stripped:
        return {}, True

    # Trim any prefix prose before the first JSON opener.
    brace_idx = stripped.find("{")
    if brace_idx > 0:
        stripped = stripped[brace_idx:]
    elif brace_idx < 0:
        # No JSON at all — return what little we can scavenge from prose
        # by regex (rare; usually means an empty/garbage response).
        return _regex_recover(content), True

    # Path 1: strict parse on the trimmed content.
    try:
        return json.loads(stripped), False
    except json.JSONDecodeError:
        pass

    # Path 2: brace/string auto-close, then strict parse.
    try:
        return json.loads(_balance_braces(stripped)), True
    except json.JSONDecodeError:
        pass

    # Path 3: regex extraction of the keys we care about (success, summary).
    return _regex_recover(stripped), True


def _regex_recover(content: str) -> dict:
    """Pull individual fields out of a malformed JSON-ish string.

    Only recovers fields the coding agent's resolver actually consults
    (``success``, ``summary``). Other fields are left absent — the
    resolver fills sensible defaults.
    """
    out: dict = {}
    m = _SUCCESS_RE.search(content)
    if m:
        out["success"] = m.group(1).lower() == "true"
    m = _SUMMARY_RE.search(content)
    if m:
        summary = m.group(1)
        # Unescape common JSON escapes; keep partial strings as-is.
        summary = summary.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        out["summary"] = summary
    return out


def format_steering_block(task: Any) -> str:
    """Return a formatted block surfacing user-posted steering notes, or "".

    The pipeline executor drains the task_inbox at each stage boundary and
    merges any note/context messages into ``task["steering_notes"]`` (a list
    of strings). LLM prompt builders should call this helper and append the
    result to their system/user prompt so the agent treats those notes as
    authoritative user input, not background context.

    Returns "" when the task dict has no steering notes — callers can safely
    concatenate the result without conditional checks.
    """
    if not isinstance(task, dict):
        return ""
    notes = task.get("steering_notes") or []
    if not notes:
        return ""
    lines = [
        "",
        "<user_steering_notes>",
        "The user posted these notes mid-task. Treat them as authoritative",
        "user instructions that override earlier assumptions. If a note",
        "contradicts the original task description, follow the note.",
        "",
    ]
    for n in notes:
        lines.append(f"- {n}")
    lines.append("</user_steering_notes>")
    lines.append("")
    return "\n".join(lines)
