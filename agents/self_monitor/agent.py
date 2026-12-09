from __future__ import annotations
"""
Self-Monitor — the team watches its own vital signs.

The MonitorAgent watches *external* sources (repos, feeds, URLs). Nothing
watched the agents themselves. This agent computes a small set of health KPIs
over recent task history and fires ``monitor_alerts`` when a threshold trips —
reusing the exact alert plumbing the external monitor already uses (the
``monitor_alerts`` table + the orchestrator's WebSocket push + briefing
surfacing). All self-alerts hang off one reserved monitor row (``__self__``).

KPIs (v1):
- **success rate** over the last ``SELF_MONITOR_WINDOW`` terminal tasks;
- **stuck tasks** — in-progress past the stale timeout (reuses the orphan sweep's detector);
- **escalation backlog** — tasks parked in ``needs_input`` awaiting a human (WS4).

Alerts dedupe on a ``[kind]`` content prefix (``db.has_open_self_alert``) so a
sustained degradation fires once and stays quiet until acknowledged (seen),
rather than re-firing every sweep.
"""
import logging
import uuid
from datetime import datetime, timezone

from config import (
    SELF_MONITOR_ID,
    SELF_MONITOR_WINDOW,
    SELF_MONITOR_MIN_SAMPLE,
    SELF_MONITOR_MIN_SUCCESS_RATE,
    SELF_MONITOR_STUCK_THRESHOLD,
    SELF_MONITOR_ESCALATION_THRESHOLD,
    TASK_STALE_TIMEOUT,
)
from utils.result_types import MonitorAlert, MonitorCheckResult
from utils.task_status import SUCCESS_TERMINAL_STATUSES

logger = logging.getLogger(__name__)

_MONITOR_NAME = "System Health"


class SelfMonitorAgent:
    def __init__(self, db):
        self._db = db

    def run(self) -> MonitorCheckResult:
        self._db.ensure_system_monitor()
        alerts: list[MonitorAlert] = []

        for check in (self._check_success_rate,
                      self._check_stuck_tasks,
                      self._check_escalation_backlog):
            try:
                fired = check()
                if fired:
                    alerts.append(fired)
            except Exception as e:  # one bad KPI must not sink the sweep
                logger.warning("Self-monitor check %s failed: %s",
                               check.__name__, e)

        return MonitorCheckResult(
            checked_count=3,
            alerts_fired=len(alerts),
            alerts=alerts,
        )

    # ------------------------------------------------------------------ KPIs
    def _check_success_rate(self):
        recent = self._db.get_recent_terminal_tasks(SELF_MONITOR_WINDOW)
        if len(recent) < SELF_MONITOR_MIN_SAMPLE:
            return None  # not enough signal to judge
        successes = sum(1 for t in recent if t["status"] in SUCCESS_TERMINAL_STATUSES)
        rate = successes / len(recent)
        if rate >= SELF_MONITOR_MIN_SUCCESS_RATE:
            return None
        return self._fire(
            "success_rate",
            f"Task success rate is {rate:.0%} over the last {len(recent)} "
            f"finished tasks (threshold {SELF_MONITOR_MIN_SUCCESS_RATE:.0%}). "
            f"The team is failing more than it succeeds — check recent failures.",
            severity="warning",
        )

    def _check_stuck_tasks(self):
        stuck = self._db.get_orphaned_tasks(TASK_STALE_TIMEOUT)
        if len(stuck) < SELF_MONITOR_STUCK_THRESHOLD:
            return None
        preview = ", ".join(stuck[:5])
        return self._fire(
            "stuck_tasks",
            f"{len(stuck)} task(s) stuck in-progress past the stale timeout "
            f"(e.g. {preview}). A worker thread may have died or a stage is hanging.",
            severity="warning",
        )

    def _check_escalation_backlog(self):
        # get_tasks_by_status is status-string based, so this is safe even before
        # any task has ever reached needs_input (returns []).
        parked = self._db.get_tasks_by_status("needs_input")
        if len(parked) < SELF_MONITOR_ESCALATION_THRESHOLD:
            return None
        return self._fire(
            "escalation_backlog",
            f"{len(parked)} task(s) are parked in needs_input awaiting a human "
            f"answer. The team is blocked on you.",
            severity="info",
        )

    # --------------------------------------------------------------- helpers
    def _fire(self, kind: str, message: str, severity: str) -> "MonitorAlert | None":
        if self._db.has_open_self_alert(kind):
            return None  # already outstanding — don't spam every sweep
        alert_id = f"self-{uuid.uuid4().hex[:12]}"
        content = f"[{kind}] {message}"
        self._db.create_monitor_alert(
            alert_id=alert_id,
            monitor_id=SELF_MONITOR_ID,
            content=content,
            severity=severity,
        )
        logger.info("Self-monitor alert fired: kind=%s severity=%s", kind, severity)
        return MonitorAlert(
            alert_id=alert_id,
            monitor_name=_MONITOR_NAME,
            content=content,
            severity=severity,
            fired_at=datetime.now(timezone.utc).isoformat(),
        )
