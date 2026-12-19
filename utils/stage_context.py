"""Per-stage execution context, propagated through ContextVars.

The pipeline executor runs every stage in a helper thread (so it can enforce a
wall-clock budget), and the Claude SDK path runs tool calls on yet another
thread pool. Thread-locals do not survive those hops; ContextVars do, as long as
each hop runs under ``contextvars.copy_context().run``.

``StageContext`` carries what tool code needs to act safely on behalf of the
stage that invoked it:

- ``task_id`` / ``agent`` / ``db``: so the command policy can consult the risk
  rules and raise approvals against the right task.
- ``cancelled``: set by the executor when the stage blows its wall-clock budget.
  Python cannot kill the abandoned stage thread, so workspace tools check this
  flag and refuse to touch the workspace once it is set. That stops a timed-out
  attempt from writing into the workspace the retry is already using. LLM calls
  check it too (before starting and while streaming), so an abandoned attempt
  stops spending quota.
"""
from __future__ import annotations

import contextvars
import threading
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class StageContext:
    task_id: str = ""
    agent: str = ""
    db: Any = None
    cancelled: threading.Event = field(default_factory=threading.Event)


current_stage: contextvars.ContextVar[Optional[StageContext]] = contextvars.ContextVar(
    "current_stage", default=None
)


class StageCancelledError(RuntimeError):
    """Raised when work is attempted on behalf of a stage that was cancelled."""


def get_stage() -> Optional[StageContext]:
    return current_stage.get()


def is_cancelled() -> bool:
    stage = current_stage.get()
    return bool(stage and stage.cancelled.is_set())


def raise_if_cancelled() -> None:
    """Stop here if the executor has given up on the stage this code runs for."""
    if is_cancelled():
        raise StageCancelledError("stage was cancelled (it exceeded its time budget)")
