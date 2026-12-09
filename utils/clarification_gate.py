from __future__ import annotations
"""
Clarification Gate — WebSocket + DB-backed human-in-the-loop Q&A.

Behaviour:
1. Agent calls request_clarification(task_id, agent, question, ..., db)
2. A 'pending' record is written to the approvals table (action_type='clarification').
3. The request is pushed to all connected WebSocket clients.
4. The pipeline thread blocks on a threading.Event (up to APPROVAL_TIMEOUT_SECONDS).
5. User responds via WebSocket 'clarify' message or POST /tasks/{id}/clarify.
6. resolve_clarification() stores the answer and unblocks the thread.
7. Timeout: returns `default` (if provided) or None after APPROVAL_TIMEOUT_SECONDS.
"""
import logging
import threading

from config import APPROVAL_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

# clarification_id -> threading.Event  (set when user responds)
_pending: dict[int, threading.Event] = {}
_answers: dict[int, str] = {}
_lock = threading.Lock()


def request_clarification(
    task_id: str,
    agent: str,
    question: str,
    choices: list[str] | None = None,
    default: str | None = None,
    db=None,
) -> str | None:
    """
    Ask the user a question and block until they answer or the timeout fires.

    Returns the user's answer string, or `default` on timeout.
    """
    if db is None:
        logger.warning("[%s] ask_user called with no DB — returning default", task_id)
        return default

    clarification_id = db.create_approval(
        task_id=task_id,
        agent=agent,
        action_type="clarification",
        description=question,
        payload={"question": question, "choices": choices or []},
    )

    event = threading.Event()
    with _lock:
        _pending[clarification_id] = event

    _push_clarification_request(clarification_id, task_id, agent, question, choices)
    _warn_if_no_clients(task_id, clarification_id)

    triggered = event.wait(timeout=APPROVAL_TIMEOUT_SECONDS)

    with _lock:
        _pending.pop(clarification_id, None)
        answer = _answers.pop(clarification_id, None)

    if not triggered or answer is None:
        logger.warning(
            "[%s] Clarification gate timed out after %ds (id=%d)",
            task_id, APPROVAL_TIMEOUT_SECONDS, clarification_id,
        )
        db.update_approval_status(clarification_id, "timeout")
        return default

    db.update_approval_status(clarification_id, "answered")
    try:
        db.save_clarification_answer(clarification_id, answer)
    except Exception:
        pass
    logger.info("[%s] Clarification answered (id=%d): %r", task_id, clarification_id, answer)
    return answer


def resolve_clarification(clarification_id: int, answer: str) -> None:
    """
    Called from the WebSocket handler when the user submits their answer.
    Unblocks the waiting pipeline thread.
    """
    with _lock:
        event = _pending.get(clarification_id)
        if event is not None:
            _answers[clarification_id] = answer
            event.set()
        else:
            logger.warning(
                "resolve_clarification called for unknown id=%d", clarification_id
            )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _warn_if_no_clients(task_id: str, clarification_id: int) -> None:
    try:
        from chat.server import ws_manager
        if ws_manager.has_connections():
            return
    except Exception:
        pass
    logger.warning(
        "[%s] Clarification pending (id=%d) but no WebSocket clients connected. "
        "Open the chat UI within %ds to answer, or the agent will use the default.",
        task_id, clarification_id, APPROVAL_TIMEOUT_SECONDS,
    )


def _push_clarification_request(
    clarification_id: int, task_id: str, agent: str,
    question: str, choices: list[str] | None,
) -> None:
    try:
        from chat.server import notify_clarification_request
        notify_clarification_request(
            clarification_id=clarification_id,
            task_id=task_id,
            agent=agent,
            question=question,
            choices=choices,
        )
    except Exception as e:
        logger.debug("WebSocket push for clarification failed: %s", e)
