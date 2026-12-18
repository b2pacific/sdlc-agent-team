from __future__ import annotations
"""
Approval Gate — WebSocket + DB-backed human-in-the-loop approvals.

Behaviour:
1. Agent calls request_approval(task_id, agent, violation, db)
2. Policy lookup: if a matching row in approval_policies says 'auto_approve' or
   'notify', the request is handled accordingly without blocking.
3. For 'require_human' (the default): a 'pending' record is written to the DB,
   the request is pushed to all connected WebSocket clients, and the pipeline
   thread blocks on a threading.Event (up to APPROVAL_TIMEOUT_SECONDS).
4. If no clients are connected and policy is 'require_human', a Slack
   notification is also attempted so operators can act remotely.
5. Timeout: auto-rejected after APPROVAL_TIMEOUT_SECONDS.

Policies:
  require_human — block until human approves/rejects (original behaviour)
  auto_approve  — log and immediately return True (no human needed)
  notify        — send notification, immediately return True (fire-and-forget)
"""
import logging
import threading
from enum import Enum
from typing import Optional

from config import APPROVAL_TIMEOUT_SECONDS
from utils.risk_checker import RiskViolation

logger = logging.getLogger(__name__)


class ApprovalPolicy(str, Enum):
    require_human = "require_human"
    auto_approve  = "auto_approve"
    notify        = "notify"


# approval_id -> threading.Event  (set when user responds)
_pending: dict[int, threading.Event] = {}
_results: dict[int, bool] = {}   # approval_id -> True (approved) / False (rejected)
_lock = threading.Lock()


def request_approval(task_id: str, agent: str, violation: RiskViolation, db,
                     action_type: str = "command", payload: dict = None) -> bool:
    """
    Request human approval for a risky action. Blocks until approved/rejected/timeout
    unless the policy for this (action_type, agent, command) is auto_approve or notify.

    Returns True if approved, False otherwise.
    """
    policy = _resolve_policy(db, action_type, agent, violation.command)

    if policy == ApprovalPolicy.auto_approve:
        logger.info(
            "[%s] Approval auto-approved (policy=auto_approve): %s",
            task_id, violation.command,
        )
        _log_decision(db, task_id, agent, violation, approved=True)
        return True

    if policy == ApprovalPolicy.notify:
        _push_approval_request(
            approval_id=0, task_id=task_id, agent=agent,
            action_type=action_type, description=violation.description,
            command=violation.command, payload=payload,
        )
        _notify_slack(task_id, agent, violation)
        logger.info(
            "[%s] Approval notified and auto-approved (policy=notify): %s",
            task_id, violation.command,
        )
        _log_decision(db, task_id, agent, violation, approved=True)
        return True

    # require_human path — create DB record and block
    approval_id = db.create_approval(
        task_id=task_id,
        agent=agent,
        action_type=action_type,
        description=violation.description,
        payload={
            "command": violation.command,
            **(payload or {}),
        },
    )

    from config import APPROVAL_FAIL_FAST_UNATTENDED
    if APPROVAL_FAIL_FAST_UNATTENDED and not _approver_reachable():
        # Nobody can answer: waiting would only freeze the stage for the full
        # timeout and then deny. Deny now so the agent can adapt.
        logger.warning(
            "[%s] Approval needed but no approver is reachable (no chat UI "
            "connected, no Slack notify configured) — denying immediately: %s",
            task_id, violation.command,
        )
        db.update_approval_status(approval_id, "no_approver")
        _log_decision(db, task_id, agent, violation, False)
        return False

    event = threading.Event()
    with _lock:
        _pending[approval_id] = event

    _push_approval_request(approval_id, task_id, agent, action_type,
                            violation.description, violation.command, payload)

    _warn_if_no_clients(task_id, approval_id)

    triggered = event.wait(timeout=APPROVAL_TIMEOUT_SECONDS)

    with _lock:
        _pending.pop(approval_id, None)
        approved = _results.pop(approval_id, None)

    if not triggered or approved is None:
        logger.warning(
            f"[{task_id}] Approval gate timed out after {APPROVAL_TIMEOUT_SECONDS}s "
            f"for command: {violation.command}"
        )
        db.update_approval_status(approval_id, "timeout")
        _log_decision(db, task_id, agent, violation, False)
        return False

    db.update_approval_status(approval_id, "approved" if approved else "rejected")
    _log_decision(db, task_id, agent, violation, approved)
    return approved


def resolve_approval(approval_id: int, approved: bool):
    """
    Called from the WebSocket handler when the user responds.
    Unblocks the waiting pipeline thread.
    """
    with _lock:
        event = _pending.get(approval_id)
        if event is not None:
            _results[approval_id] = approved
            event.set()
        else:
            logger.warning(f"resolve_approval called for unknown approval_id={approval_id}")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _resolve_policy(db, action_type: str, agent: str, command: str) -> ApprovalPolicy:
    """Look up the configured policy, defaulting to require_human."""
    try:
        raw = db.get_approval_policy(action_type, agent, command)
        return ApprovalPolicy(raw)
    except Exception:
        return ApprovalPolicy.require_human


def _approver_reachable() -> bool:
    """True if a human could plausibly answer within the timeout."""
    try:
        from chat.server import ws_manager
        if ws_manager.has_connections():
            return True
    except Exception:
        pass
    try:
        from config import SLACK_APPROVAL_NOTIFY_EMAIL
        return bool(SLACK_APPROVAL_NOTIFY_EMAIL)
    except Exception:
        return False


def _warn_if_no_clients(task_id: str, approval_id: int) -> None:
    """Log a warning and attempt Slack notification when no UI is connected."""
    try:
        from chat.server import ws_manager
        if ws_manager.has_connections():
            return
    except Exception:
        pass

    logger.warning(
        "[%s] Approval pending (id=%d) but no WebSocket clients connected. "
        "Open the chat UI within %ds to approve, or it will auto-reject.",
        task_id, approval_id, APPROVAL_TIMEOUT_SECONDS,
    )
    # Fire Slack notification so operators can act without the chat UI.
    _notify_slack_pending(task_id, approval_id)


def _notify_slack_pending(task_id: str, approval_id: int) -> None:
    """Send a Slack DM to the configured operator when no UI client is present."""
    try:
        from config import SLACK_APPROVAL_NOTIFY_EMAIL
        if not SLACK_APPROVAL_NOTIFY_EMAIL:
            return
        from utils.llm_client import current_agent as _ca
        agent = _ca.get() or "agent"
        _send_slack_dm(
            SLACK_APPROVAL_NOTIFY_EMAIL,
            f":warning: *Approval required* for task `{task_id}` "
            f"(id={approval_id}). Open the chat UI within "
            f"{APPROVAL_TIMEOUT_SECONDS}s to respond.",
        )
    except Exception as e:
        logger.debug(f"Slack approval notification failed: {e}")


def _notify_slack(task_id: str, agent: str, violation: RiskViolation) -> None:
    """Fire-and-forget Slack notification for 'notify' policy actions."""
    try:
        from config import SLACK_APPROVAL_NOTIFY_EMAIL
        if not SLACK_APPROVAL_NOTIFY_EMAIL:
            return
        _send_slack_dm(
            SLACK_APPROVAL_NOTIFY_EMAIL,
            f":information_source: *Auto-approved action* in task `{task_id}` "
            f"by agent `{agent}`: `{violation.command}`",
        )
    except Exception as e:
        logger.debug(f"Slack notify-policy notification failed: {e}")


def _send_slack_dm(email: str, message: str) -> None:
    from utils.tool_runner import ToolRunner
    runner = ToolRunner()
    runner.execute("send_slack_dm", {"email": email, "message": message})


def _push_approval_request(approval_id: int, task_id: str, agent: str,
                            action_type: str, description: str,
                            command: str, payload: dict = None):
    try:
        from chat.server import notify_approval_request
        notify_approval_request(
            approval_id=approval_id,
            task_id=task_id,
            agent=agent,
            action_type=action_type,
            description=description,
            payload={"command": command, **(payload or {})},
        )
    except Exception as e:
        logger.debug(f"WebSocket push for approval failed: {e}")


def _log_decision(db, task_id: str, agent: str, violation: RiskViolation, approved: bool):
    outcome = "APPROVED" if approved else "REJECTED"
    db.log_capability_use(
        task_id,
        agent,
        "approval_gate",
        detail=f"{outcome}: {violation.command}",
        violation=not approved,
    )
    logger.info(f"[{task_id}] Approval gate {outcome} for command: {violation.command}")
