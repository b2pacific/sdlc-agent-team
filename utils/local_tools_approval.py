from __future__ import annotations
"""
Per-task, per-MCP-server approval cache for local Claude Code MCP servers.

The first time an agent in a task tries to call a tool from a given MCP
server (e.g. ``mcp__datadog__query_service_metrics``), this module asks
the human via the existing approval gate (DB row + WebSocket push +
chat-UI prompt). The decision is cached against ``(task_id, server)``
so subsequent calls in the same task don't re-prompt.

A ``False`` cache entry is sticky — once denied, the rest of the task
will not re-ask. A new task starts with a fresh cache.
"""
import logging
import threading
from typing import Optional

from utils.approval_gate import request_approval
from utils.risk_checker import RiskViolation

logger = logging.getLogger(__name__)

# (task_id, server_name) -> bool. Missing = not yet asked.
_cache: dict[tuple[str, str], bool] = {}
_lock = threading.Lock()


def is_approved(task_id: str, server: str) -> Optional[bool]:
    """Return cached decision, or None if not yet asked for this task+server."""
    with _lock:
        return _cache.get((task_id, server))


def _cache_decision(task_id: str, server: str, approved: bool) -> None:
    with _lock:
        _cache[(task_id, server)] = approved


def request(task_id: str, agent: str, server: str, db) -> bool:
    """Ask for human approval for ``agent`` to use MCP ``server`` on this task.

    Idempotent: cached after the first call for this ``(task_id, server)``.
    Blocks the calling thread on the underlying approval gate.
    """
    cached = is_approved(task_id, server)
    if cached is not None:
        return cached

    violation = RiskViolation(
        description=(
            f"Agent '{agent}' wants to use the local MCP server '{server}' "
            f"for this task. Approve once to allow every call to "
            f"mcp__{server}__* during this task; reject to block all calls."
        ),
        rule_id=0,
        command=f"mcp__{server}__*",
    )
    approved = request_approval(
        task_id=task_id,
        agent=agent,
        violation=violation,
        db=db,
        action_type="mcp_use",
        payload={"server": server},
    )
    _cache_decision(task_id, server, approved)
    logger.info(
        "[%s] local_tools_approval: server=%s agent=%s decision=%s",
        task_id, server, agent, "APPROVED" if approved else "REJECTED",
    )
    return approved


def reset_task(task_id: str) -> None:
    """Drop all cached decisions for a task (e.g. on retry / restart)."""
    with _lock:
        for key in list(_cache.keys()):
            if key[0] == task_id:
                del _cache[key]
