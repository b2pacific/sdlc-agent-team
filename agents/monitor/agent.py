from __future__ import annotations
"""
Monitor Agent — proactive external signal monitoring.

Registers named monitors against external sources and checks them on a
configurable interval. Fires an alert only when the state changes, making
it fundamentally different from the Scheduler (which always fires).

Supported source types:
  - github_repo    : new issues or PRs opened since last check
  - rss_feed       : new items in an RSS/Atom feed
  - url_change     : SHA-256 content hash change on a page
  - github_issue   : state / label / comment-count change on a specific issue
  - custom_query   : LLM evaluates a user-defined condition against fresh data
"""
import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone

from config import OPENAI_API_KEY
from utils.model_router import model_for
from db.manager import DatabaseManager
from utils.result_types import MonitorAlert, MonitorCheckResult
from utils.tool_runner import ToolRunner

logger = logging.getLogger(__name__)

# Required config keys per source type
_REQUIRED_CONFIG: dict[str, list] = {
    "github_repo":  ["repo"],
    "rss_feed":     ["feed_url"],
    "url_change":   ["url"],
    "github_issue": ["repo", "number"],
    "custom_query": ["url"],   # url or feed_url; condition_prompt lives at top level
}

VALID_SOURCE_TYPES = set(_REQUIRED_CONFIG.keys())


class MonitorAgent:
    def __init__(self, db: DatabaseManager):
        self._db = db
        self._tool_runner = ToolRunner()

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def run(self, action: str, **kwargs) -> MonitorCheckResult:
        if action == "register":
            return self._register(kwargs)
        elif action == "check_all":
            return self._check_all()
        elif action == "list":
            return self._list()
        elif action == "delete":
            return self._delete(kwargs["monitor_id"])
        elif action == "list_alerts":
            return self._list_alerts(
                monitor_id=kwargs.get("monitor_id"),
                unseen_only=kwargs.get("unseen_only", False),
                limit=kwargs.get("limit", 50),
            )
        else:
            raise ValueError(f"Unknown monitor action: {action!r}")

    # ------------------------------------------------------------------
    # Register
    # ------------------------------------------------------------------

    def _register(self, kwargs: dict) -> MonitorCheckResult:
        source_type = kwargs.get("source_type", "")
        if source_type not in VALID_SOURCE_TYPES:
            raise ValueError(
                f"Invalid source_type {source_type!r}. "
                f"Must be one of: {', '.join(sorted(VALID_SOURCE_TYPES))}"
            )

        config = kwargs.get("config", {})
        required = _REQUIRED_CONFIG[source_type]
        missing = [k for k in required if k not in config]
        if missing:
            raise ValueError(
                f"Missing required config keys for {source_type}: {missing}"
            )

        monitor_id = kwargs.get("monitor_id") or f"mon-{uuid.uuid4().hex[:8]}"
        name = kwargs.get("name") or f"{source_type}-{monitor_id}"
        condition_prompt = kwargs.get("condition_prompt", "")
        check_interval_seconds = int(kwargs.get("check_interval_seconds", 3600))

        self._db.create_monitor(
            monitor_id=monitor_id,
            name=name,
            source_type=source_type,
            config=config,
            condition_prompt=condition_prompt,
            check_interval_seconds=check_interval_seconds,
        )
        logger.info(f"Registered monitor '{name}' ({source_type}) id={monitor_id}")
        return MonitorCheckResult(
            checked_count=0,
            alerts_fired=0,
            alerts=[],
        )

    # ------------------------------------------------------------------
    # Check all due monitors
    # ------------------------------------------------------------------

    def _check_all(self) -> MonitorCheckResult:
        due = self._db.get_due_monitors()
        if not due:
            return MonitorCheckResult()

        all_alerts: list[MonitorAlert] = []

        for monitor in due:
            try:
                new_alerts = self._check_one(monitor)
                all_alerts.extend(new_alerts)
            except Exception as e:
                logger.warning(f"Monitor check failed for {monitor['id']}: {e}")

        return MonitorCheckResult(
            checked_count=len(due),
            alerts_fired=len(all_alerts),
            alerts=all_alerts,
        )

    def _check_one(self, monitor: dict) -> list[MonitorAlert]:
        source_type = monitor["source_type"]
        config = monitor["config"]
        last_state = monitor.get("last_state")

        if source_type == "github_repo":
            current_state, new_items = self._check_github_repo(config, last_state)
        elif source_type == "rss_feed":
            current_state, new_items = self._check_rss_feed(config, last_state)
        elif source_type == "url_change":
            current_state, new_items = self._check_url_change(config, last_state)
        elif source_type == "github_issue":
            current_state, new_items = self._check_github_issue(config, last_state)
        elif source_type == "custom_query":
            current_state, new_items = self._check_custom_query(
                config, last_state, monitor.get("condition_prompt", "")
            )
        else:
            logger.warning(f"Unknown source_type: {source_type}")
            return []

        # Persist updated state regardless of alerts
        self._db.update_monitor_state(monitor["id"], current_state)

        alerts = []
        for item in new_items:
            alert_id = f"alert-{uuid.uuid4().hex[:12]}"
            severity = item.get("severity", "info")
            content = item.get("content", str(item))
            self._db.create_monitor_alert(
                alert_id=alert_id,
                monitor_id=monitor["id"],
                content=content,
                severity=severity,
            )
            alerts.append(MonitorAlert(
                alert_id=alert_id,
                monitor_name=monitor["name"],
                content=content,
                severity=severity,
                fired_at=datetime.now(timezone.utc).isoformat(),
            ))
            logger.info(
                f"Alert fired: monitor={monitor['name']} severity={severity} "
                f"content={content[:80]!r}"
            )

        return alerts

    # ------------------------------------------------------------------
    # Per-source check logic
    # ------------------------------------------------------------------

    def _check_github_repo(self, config: dict, last_state) -> tuple[dict, list]:
        """Detect new issues and PRs in a GitHub repo."""
        repo = config["repo"]
        try:
            data = self._tool_runner.execute("fetch_github_issue", {"repo": repo, "number": 1})
            # fetch_github_issue for a single issue is not what we want here.
            # Use search instead via gh CLI through tool_runner.
            # We'll use search_github_repos isn't right either.
            # Better: fetch the repo's issues list via a direct URL fetch.
            issues_url = f"https://api.github.com/repos/{repo}/issues?state=open&per_page=20&sort=created&direction=desc"
            raw = self._tool_runner.execute("fetch_url", {"url": issues_url})
            items = json.loads(raw.get("content", "[]"))
            if not isinstance(items, list):
                items = []
        except Exception as e:
            logger.warning(f"GitHub repo check failed for {repo}: {e}")
            items = []

        current_ids = {str(item.get("number")) for item in items if isinstance(item, dict)}
        last_ids = set(last_state.get("ids", [])) if last_state else set()

        new_items = []
        for item in items:
            if not isinstance(item, dict):
                continue
            num = str(item.get("number", ""))
            if num and num not in last_ids:
                title = item.get("title", "")
                url = item.get("html_url", "")
                is_pr = "pull_request" in item
                kind = "PR" if is_pr else "Issue"
                new_items.append({
                    "content": f"New {kind} #{num} in {repo}: {title} — {url}",
                    "severity": "info",
                })

        return {"ids": list(current_ids)}, new_items

    def _check_rss_feed(self, config: dict, last_state) -> tuple[dict, list]:
        """Detect new RSS feed items."""
        feed_url = config["feed_url"]
        max_items = config.get("max_items", 20)

        try:
            result = self._tool_runner.execute(
                "fetch_rss_feed", {"feed_url": feed_url, "max_items": max_items}
            )
            items = result.get("items", [])
        except Exception as e:
            logger.warning(f"RSS feed check failed for {feed_url}: {e}")
            items = []

        # Use link as stable identifier
        current_ids = {item.get("link", item.get("title", "")) for item in items}
        last_ids = set(last_state.get("ids", [])) if last_state else set()

        new_items = []
        for item in items:
            item_id = item.get("link") or item.get("title", "")
            if item_id and item_id not in last_ids:
                title = item.get("title", "(no title)")
                link = item.get("link", "")
                new_items.append({
                    "content": f"New feed item: {title} — {link}",
                    "severity": "info",
                })

        return {"ids": list(current_ids)}, new_items

    def _check_url_change(self, config: dict, last_state) -> tuple[dict, list]:
        """Detect content hash changes on a URL."""
        url = config["url"]
        try:
            result = self._tool_runner.execute("fetch_url", {"url": url})
            content = result.get("content", "")
            current_hash = hashlib.sha256(content.encode()).hexdigest()
        except Exception as e:
            logger.warning(f"URL change check failed for {url}: {e}")
            return last_state or {}, []

        last_hash = last_state.get("hash") if last_state else None
        new_items = []
        if last_hash is not None and current_hash != last_hash:
            new_items.append({
                "content": f"Page content changed: {url}",
                "severity": "info",
            })

        return {"hash": current_hash}, new_items

    def _check_github_issue(self, config: dict, last_state) -> tuple[dict, list]:
        """Detect state/label/comment changes on a specific GitHub issue."""
        repo = config["repo"]
        number = int(config["number"])
        try:
            result = self._tool_runner.execute(
                "fetch_github_issue", {"repo": repo, "number": number}
            )
        except Exception as e:
            logger.warning(f"GitHub issue check failed for {repo}#{number}: {e}")
            return last_state or {}, []

        current_state = {
            "state": result.get("state", ""),
            "labels": sorted(
                lbl.get("name", "") if isinstance(lbl, dict) else str(lbl)
                for lbl in result.get("labels", [])
            ),
            "comment_count": len(result.get("comments", [])),
        }

        new_items = []
        if last_state:
            changes = []
            if current_state["state"] != last_state.get("state"):
                changes.append(f"state: {last_state.get('state')} → {current_state['state']}")
            if current_state["labels"] != last_state.get("labels"):
                changes.append(f"labels changed")
            if current_state["comment_count"] != last_state.get("comment_count"):
                delta = current_state["comment_count"] - (last_state.get("comment_count") or 0)
                if delta > 0:
                    changes.append(f"{delta} new comment(s)")
            if changes:
                new_items.append({
                    "content": (
                        f"GitHub {repo}#{number} updated: "
                        + "; ".join(changes)
                    ),
                    "severity": "info",
                })

        return current_state, new_items

    def _check_custom_query(self, config: dict, last_state,
                             condition_prompt: str) -> tuple[dict, list]:
        """LLM evaluates a user-defined condition against freshly fetched content."""
        url = config.get("url") or config.get("feed_url", "")
        if not url:
            return last_state or {}, []

        try:
            result = self._tool_runner.execute("fetch_url", {"url": url})
            content = result.get("content", "")
        except Exception as e:
            logger.warning(f"Custom query fetch failed for {url}: {e}")
            return last_state or {}, []

        current_hash = hashlib.sha256(content.encode()).hexdigest()
        last_hash = last_state.get("hash") if last_state else None

        # Only call LLM when content has changed (avoid redundant calls)
        if last_hash is not None and current_hash == last_hash:
            return last_state, []

        # Evaluate condition via LLM
        from utils.llm_client import call_llm
        prompt = condition_prompt or "Has anything notable or important happened? Reply YES or NO and a brief reason."
        try:
            answer = call_llm(
                [
                    {"role": "system", "content": "You evaluate whether a condition is met given page content. Be concise."},
                    {"role": "user", "content": f"Content:\n{content[:3000]}\n\nCondition: {prompt}"},
                ],
                model=model_for("monitor"),
                agent="monitor",
            ).strip()
        except Exception as e:
            logger.warning(f"Custom query LLM call failed: {e}")
            return {"hash": current_hash}, []

        new_items = []
        if answer.upper().startswith("YES"):
            new_items.append({
                "content": f"Monitor condition met for {url}: {answer}",
                "severity": "info",
            })

        return {"hash": current_hash, "last_answer": answer}, new_items

    # ------------------------------------------------------------------
    # List / delete
    # ------------------------------------------------------------------

    def _list(self) -> MonitorCheckResult:
        monitors = self._db.list_monitors()
        # Return as a check result with 0 alerts — callers inspect DB directly
        logger.info(f"Listing {len(monitors)} monitor(s)")
        return MonitorCheckResult(checked_count=len(monitors))

    def _delete(self, monitor_id: str) -> MonitorCheckResult:
        self._db.disable_monitor(monitor_id)
        logger.info(f"Disabled monitor {monitor_id}")
        return MonitorCheckResult()

    def _list_alerts(self, monitor_id=None, unseen_only=False,
                     limit=50) -> MonitorCheckResult:
        rows = self._db.list_alerts(
            monitor_id=monitor_id, unseen_only=unseen_only, limit=limit
        )
        alerts = [
            MonitorAlert(
                alert_id=r["id"],
                monitor_name=r.get("monitor_name", ""),
                content=r["content"],
                severity=r.get("severity", "info"),
                fired_at=r.get("fired_at", ""),
            )
            for r in rows
        ]
        return MonitorCheckResult(
            checked_count=0,
            alerts_fired=len(alerts),
            alerts=alerts,
        )
