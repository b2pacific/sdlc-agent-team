from __future__ import annotations
"""
Discovery of the user's local Claude Code MCP servers and Skills.

Reads two sources:
  * ``~/.claude.json``  → ``mcpServers`` dict (HTTP-transport MCP entries)
  * ``~/.claude/skills/*/SKILL.md`` → YAML frontmatter with ``name`` and ``description``

The registries are cached for the lifetime of the process. Call
``refresh()`` to rebuild from disk.
"""
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_CLAUDE_JSON  = Path(os.path.expanduser("~/.claude.json"))
_SKILLS_DIR   = Path(os.path.expanduser("~/.claude/skills"))

_lock = threading.Lock()
_mcp_cache: dict[str, dict[str, Any]] | None = None
_skills_cache: dict[str, dict[str, str]] | None = None


def _load_mcps() -> dict[str, dict[str, Any]]:
    if not _CLAUDE_JSON.is_file():
        logger.info("local_tools: %s not found; no MCPs discovered", _CLAUDE_JSON)
        return {}
    try:
        data = json.loads(_CLAUDE_JSON.read_text())
    except Exception as exc:
        logger.warning("local_tools: failed to parse %s: %s", _CLAUDE_JSON, exc)
        return {}
    servers = data.get("mcpServers") or {}
    out: dict[str, dict[str, Any]] = {}
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        # Only HTTP-transport entries are wired through to the SDK today.
        # stdio/sse entries are deliberately skipped — they need extra plumbing
        # (subprocess management, headers) we don't yet support.
        if cfg.get("type") == "http" and cfg.get("url"):
            out[name] = {"type": "http", "url": cfg["url"]}
            if isinstance(cfg.get("headers"), dict):
                out[name]["headers"] = cfg["headers"]
    return out


_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Tiny YAML frontmatter parser — only handles `key: value` and `key: >- multiline`.

    Good enough for SKILL.md files, which follow a narrow shape.
    """
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    body = m.group(1)
    out: dict[str, str] = {}
    current_key: str | None = None
    multiline_buf: list[str] = []
    for raw in body.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if current_key is not None and line.startswith((" ", "\t")):
            multiline_buf.append(line.strip())
            continue
        if current_key is not None:
            out[current_key] = " ".join(multiline_buf).strip()
            current_key = None
            multiline_buf = []
        if ":" in line:
            key, _, val = line.partition(":")
            key = key.strip()
            val = val.strip()
            if val in ("", ">-", ">", "|"):
                current_key = key
                multiline_buf = []
            else:
                out[key] = val.strip('"').strip("'")
    if current_key is not None:
        out[current_key] = " ".join(multiline_buf).strip()
    return out


def _load_skills() -> dict[str, dict[str, str]]:
    if not _SKILLS_DIR.is_dir():
        logger.info("local_tools: %s not found; no skills discovered", _SKILLS_DIR)
        return {}
    out: dict[str, dict[str, str]] = {}
    for child in _SKILLS_DIR.iterdir():
        if not child.is_dir():
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            continue
        try:
            text = skill_md.read_text()
        except Exception as exc:
            logger.warning("local_tools: failed to read %s: %s", skill_md, exc)
            continue
        meta = _parse_frontmatter(text)
        name = meta.get("name") or child.name
        description = meta.get("description") or ""
        out[name] = {"name": name, "description": description}
    return out


def discover_mcps() -> dict[str, dict[str, Any]]:
    """Return ``{server_name: McpHttpServerConfig}``. Cached."""
    global _mcp_cache
    with _lock:
        if _mcp_cache is None:
            _mcp_cache = _load_mcps()
        return dict(_mcp_cache)


def discover_skills() -> dict[str, dict[str, str]]:
    """Return ``{skill_name: {"name": ..., "description": ...}}``. Cached."""
    global _skills_cache
    with _lock:
        if _skills_cache is None:
            _skills_cache = _load_skills()
        return dict(_skills_cache)


def refresh() -> None:
    """Drop caches so the next call re-reads from disk."""
    global _mcp_cache, _skills_cache
    with _lock:
        _mcp_cache = None
        _skills_cache = None
