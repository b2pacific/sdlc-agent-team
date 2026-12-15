from __future__ import annotations
"""
Task steering inbox — user-posted notes/context/cancel requests delivered to a
running pipeline at each stage boundary.

Flow:
  1. User posts in a task thread → chat agent classifies and calls one of
     post_note / post_context / post_cancel.
  2. Pipeline executor calls drain() right before each stage's resolve_inputs,
     merges note/context messages into task["steering_notes"], and exits
     gracefully when peek_cancel() is True.
  3. UI rehydrates pending messages on reconnect via list_pending().

This module is a thin wrapper around db/manager.py so callers don't construct
SQL. All persistence and atomicity live in the DB layer.
"""
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InboxMessage:
    id: int
    task_id: str
    kind: str          # 'note' | 'context' | 'cancel'
    content: str
    source: str        # 'user' | 'chat_agent' | 'decider'
    priority: int
    created_at: str

    @classmethod
    def from_row(cls, row: dict) -> "InboxMessage":
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            kind=row["kind"],
            content=row["content"],
            source=row["source"],
            priority=row.get("priority", 0) or 0,
            created_at=row["created_at"],
        )


# -----------------------------------------------------------------------------
# Posting
# -----------------------------------------------------------------------------

def post_message(task_id: str, kind: str, content: str,
                 source: str, db: Any, priority: int = 0) -> int:
    """Generic poster. Most callers should use the convenience helpers below."""
    msg_id = db.add_inbox_message(
        task_id=task_id, kind=kind, content=content,
        source=source, priority=priority,
    )
    try:
        db.log_capability_use(
            task_id, source, f"inbox_post:{kind}", content[:120], violation=False,
        )
    except Exception:
        pass  # audit best-effort
    logger.info(
        "[%s] inbox <- %s (kind=%s, source=%s, id=%d)",
        task_id, content[:60].replace("\n", " "), kind, source, msg_id,
    )
    return msg_id


def post_note(task_id: str, content: str, source: str, db: Any) -> int:
    """Steering note — agent is told to treat as authoritative."""
    return post_message(task_id, "note", content, source, db)


def post_context(task_id: str, content: str, source: str, db: Any) -> int:
    """Additional context the agent may have missed."""
    return post_message(task_id, "context", content, source, db)


def post_cancel(task_id: str, reason: str, source: str, db: Any) -> int:
    """Request graceful cancellation; pipeline exits at next stage boundary."""
    return post_message(task_id, "cancel", reason, source, db, priority=10)


# -----------------------------------------------------------------------------
# Reading
# -----------------------------------------------------------------------------

def drain(task_id: str, stage_idx: int, agent: str, db: Any) -> list[InboxMessage]:
    """Atomically consume all pending messages for the task.

    Called by the pipeline executor at the start of each stage. Returns the
    messages in priority order; the caller is responsible for routing them
    (cancel → exit, note/context → inject into task dict).
    """
    rows = db.drain_inbox(task_id, stage_idx, agent)
    if rows:
        logger.info(
            "[%s] inbox drained at stage %d (%s): %d message(s)",
            task_id, stage_idx, agent, len(rows),
        )
        try:
            db.log_capability_use(
                task_id, "pipeline", "inbox_drain",
                f"stage={stage_idx} agent={agent} count={len(rows)}",
                violation=False,
            )
        except Exception:
            pass
    return [InboxMessage.from_row(r) for r in rows]


def is_cancel_pending(task_id: str, db: Any) -> bool:
    """Peek for a pending cancel without consuming."""
    return bool(db.peek_cancel(task_id))


def list_pending(task_id: str, db: Any) -> list[InboxMessage]:
    """Unconsumed messages, in delivery order. Used for UI rehydration."""
    return [InboxMessage.from_row(r) for r in db.list_pending_inbox(task_id)]


def list_recent(task_id: str, db: Any, limit: int = 50) -> list[InboxMessage]:
    """Recent messages (consumed or not), oldest first. UI thread display."""
    return [InboxMessage.from_row(r) for r in db.list_recent_inbox(task_id, limit)]
