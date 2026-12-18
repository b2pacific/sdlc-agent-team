from __future__ import annotations

from dataclasses import dataclass
from typing import Any

READY, WAITING, LEASED = "ready", "waiting", "leased"
DONE, DEAD, CANCELLED = "done", "dead", "cancelled"
STATES = (READY, WAITING, LEASED, DONE, DEAD, CANCELLED)
FINISHED = frozenset((DONE, DEAD, CANCELLED))


@dataclass
class Job:
    id: int
    payload: Any
    priority: int = 0
    dedup_key: str | None = None
    state: str = READY
    attempts: int = 0
    ready_at: float = 0.0
    token: int | None = None
    expires_at: float = 0.0


@dataclass(frozen=True)
class Lease:
    job_id: int
    token: int
    payload: Any
    attempt: int
    expires_at: float
