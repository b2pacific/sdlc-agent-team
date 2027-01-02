"""Read Claude Code transcripts (``~/.claude/projects/<project>/<session>.jsonl``).

Terminal and hub sessions write the same files. They can be tens of megabytes,
so only the end of a file is read.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from claude_agent_sdk import project_key_for_directory

_SESSION_ID = re.compile(r"[0-9a-fA-F-]{36}")
_TOOL_DETAIL_KEYS = ("description", "command", "file_path", "pattern", "query", "url", "prompt", "skill")
SUMMARY_BYTES = 512 * 1024
VIEW_BYTES = 4 * 1024 * 1024

_paths: dict[str, Path] = {}
_summaries: dict[str, tuple[tuple[int, int], dict]] = {}


def projects_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return Path(base) / "projects"


def find(session_id: str) -> Path | None:
    if not _SESSION_ID.fullmatch(session_id or ""):
        return None
    cached = _paths.get(session_id)
    if cached and cached.exists():
        return cached
    matches = list(projects_dir().glob(f"*/{session_id}.jsonl"))
    if not matches:
        return None
    _paths[session_id] = max(matches, key=lambda p: p.stat().st_mtime)
    return _paths[session_id]


def _tail_rows(path: Path, max_bytes: int):
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        start = max(0, size - max_bytes)
        f.seek(start)
        if start:
            f.readline()  # drop the partial first line
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue  # a line still being written
            if isinstance(row, dict):
                yield row


def tool_detail(tool_input: dict) -> str:
    for key in _TOOL_DETAIL_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:300]
    return ""


def _entries(row: dict):
    """Turn one transcript row into what the page shows."""
    if row.get("type") not in ("user", "assistant") or row.get("isSidechain") or row.get("isMeta"):
        return
    content = (row.get("message") or {}).get("content")
    when = row.get("timestamp")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    for block in content or []:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text" and block.get("text", "").strip():
            yield {"role": row["type"], "text": block["text"], "at": when}
        elif kind == "tool_use":
            yield {"role": "tool", "tool": block.get("name", ""), "id": block.get("id", ""),
                   "text": tool_detail(block.get("input") or {}), "at": when}


def tool_call(session_id: str, tool_id: str, limit: int = 20_000) -> dict:
    """What one tool call did in full: its input and its result."""
    found = {"input": {}, "output": "", "error": False}
    path = find(session_id)
    for row in _tail_rows(path, VIEW_BYTES) if path else ():
        content = (row.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id") == tool_id:
                found["input"] = {k: v[:limit] if isinstance(v, str) else v
                                  for k, v in (block.get("input") or {}).items()}
            elif block.get("type") == "tool_result" and block.get("tool_use_id") == tool_id:
                out = block.get("content") or ""
                if isinstance(out, list):
                    out = "\n".join(b.get("text") or f"[{b.get('type')}]" for b in out if isinstance(b, dict))
                found["output"], found["error"] = str(out)[:limit], bool(block.get("is_error"))
    return found


def resume_folder(session_id: str) -> str | None:
    """The folder to resume a session from. Claude Code looks a session up by its
    original folder, which may not be the one it works in now."""
    path = find(session_id)
    if not path:
        return None
    seen = set()
    with open(path, "rb") as f:
        for line in f:
            if b'"cwd"' not in line:
                continue
            try:
                folder = json.loads(line).get("cwd")
            except (ValueError, AttributeError):
                continue
            if folder and folder not in seen:
                seen.add(folder)
                if project_key_for_directory(folder) == path.parent.name and os.path.isdir(folder):
                    return folder
    return None


def conversation(session_id: str, limit: int = 200, max_bytes: int = VIEW_BYTES) -> list[dict]:
    path = find(session_id)
    if not path:
        return []
    return [e for row in _tail_rows(path, max_bytes) for e in _entries(row)][-limit:]


def summary(session_id: str) -> dict:
    """Latest reply, branch and activity time. Cached until the file changes."""
    path = find(session_id)
    if not path:
        return {}
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _summaries.get(session_id)
    if cached and cached[0] == stamp:
        return cached[1]
    result = {"last_text": "", "branch": "", "last_activity": None}
    for row in _tail_rows(path, SUMMARY_BYTES):
        branch = row.get("gitBranch")
        if branch:
            result["branch"] = "" if branch == "HEAD" else branch
        for entry in _entries(row):
            result["last_activity"] = entry["at"] or result["last_activity"]
            if entry["role"] == "assistant":
                result["last_text"] = entry["text"][:600]
    _summaries[session_id] = (stamp, result)
    return result
