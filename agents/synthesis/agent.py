from __future__ import annotations
"""
Synthesis Agent — daily briefing generator.

Gathers context from all available sources (tasks, memory, productivity,
monitor alerts, knowledge base) and synthesises a structured BriefingResult
via LLM. All data gathering is read-only; no approval gates are triggered.

Usage:
  agent.run(task)                          # uses config defaults
  agent.run(task, lookback_hours=48)       # custom lookback window
  agent.run(task, sections=["tasks","alerts"])  # limit sections
"""
import logging
import uuid

from config import BRIEFING_LOOKBACK_HOURS
from db.manager import DatabaseManager
from utils.result_types import BriefingResult
from .llm import generate_briefing

logger = logging.getLogger(__name__)


class SynthesisAgent:
    def __init__(self, db: DatabaseManager,
                 memory_agent=None, productivity_agent=None):
        self._db = db
        self._memory = memory_agent
        self._productivity = productivity_agent

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def run(self, task: dict = None, lookback_hours: int = None,
            sections: list = None) -> BriefingResult:
        lookback = lookback_hours or BRIEFING_LOOKBACK_HOURS

        data = {}

        # 1. Tasks — recent activity
        data["tasks"] = self._gather_tasks(lookback)

        # 2. Memory insights
        data["memory_insights"] = self._gather_memory()

        # 3. Productivity — calendar + email (read-only; degrade gracefully)
        productivity_data = self._gather_productivity()
        data["calendar"] = productivity_data.get("calendar", [])
        data["emails"] = productivity_data.get("emails", [])

        # 4. Monitor alerts — unseen only
        data["alerts"] = self._gather_alerts()

        # 5. Filter to requested sections if specified
        if sections:
            allowed = {s.lower() for s in sections}
            data = {k: v for k, v in data.items()
                    if any(s in k.lower() for s in allowed)}

        # Generate briefing via LLM
        briefing_id = f"brief-{uuid.uuid4().hex[:12]}"
        result = generate_briefing(data)
        result = BriefingResult(
            sections=result.sections,
            priorities=result.priorities,
            summary=result.summary,
            briefing_id=briefing_id,
        )

        # Persist briefing
        sections_payload = [s.model_dump() for s in result.sections]
        self._db.save_briefing(briefing_id, sections_payload, result.summary)

        # Mark alerts as seen (they are now included in this briefing)
        alert_ids = [a.get("id") for a in data.get("alerts", []) if a.get("id")]
        if alert_ids:
            self._db.mark_alerts_seen(alert_ids, briefing_id)

        logger.info(f"Briefing generated: {briefing_id} ({len(result.sections)} sections)")
        return result

    # ------------------------------------------------------------------
    # Data gathering helpers
    # ------------------------------------------------------------------

    def _gather_tasks(self, lookback_hours: int) -> list:
        try:
            tasks = self._db.get_tasks_since(hours=lookback_hours)
            summary = []
            for t in tasks[:20]:  # cap to avoid token bloat
                summary.append({
                    "task_id": t.get("task_id"),
                    "description": t.get("description", "")[:120],
                    "status": t.get("status"),
                })
            return summary
        except Exception as e:
            logger.warning(f"Task gather failed: {e}")
            return []

    def _gather_memory(self) -> list:
        if not self._memory:
            return []
        try:
            result = self._memory.run(
                action="query",
                keywords=["pattern", "error", "preference", "improvement"],
                limit=8,
            )
            return [m.content for m in result.memories]
        except Exception as e:
            logger.warning(f"Memory gather failed: {e}")
            return []

    def _gather_productivity(self) -> dict:
        if not self._productivity:
            return {}
        try:
            # Ask productivity agent for today's events and unread emails
            # We pass a read-only task description; the agent will not write
            mock_task = {
                "task_id": "briefing-internal",
                "description": (
                    "List today's calendar events and the 5 most recent unread emails. "
                    "Do NOT send any emails or create any events."
                ),
            }
            result = self._productivity.run(task=mock_task)
            return result.data or {}
        except Exception as e:
            logger.warning(f"Productivity gather failed: {e}")
            return {}

    def _gather_alerts(self) -> list:
        try:
            rows = self._db.get_unseen_alerts(limit=20)
            return [
                {
                    "id": r["id"],
                    "monitor_name": r.get("monitor_name", ""),
                    "content": r["content"],
                    "severity": r.get("severity", "info"),
                    "fired_at": r.get("fired_at", ""),
                }
                for r in rows
            ]
        except Exception as e:
            logger.warning(f"Alert gather failed: {e}")
            return []
