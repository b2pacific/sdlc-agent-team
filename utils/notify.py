"""Out-of-band notifications for when a task genuinely needs a human.

The chat UI only reaches someone who has it open. When a task parks in
``needs_input`` (or an unattended timeout fires), also:

- send a Slack DM to ``SLACK_APPROVAL_NOTIFY_EMAIL`` when configured;
- show a macOS desktop notification when ``NOTIFY_DESKTOP`` is true.

Best effort and non-blocking for the pipeline: failures are logged, never raised.
"""
from __future__ import annotations

import logging
import subprocess
import sys

logger = logging.getLogger(__name__)


def _applescript_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def desktop(title: str, message: str) -> bool:
    from config import NOTIFY_DESKTOP
    if not NOTIFY_DESKTOP or sys.platform != "darwin":
        return False
    script = (f"display notification {_applescript_str(message[:240])} "
              f"with title {_applescript_str(title[:80])}")
    try:
        subprocess.run(["/usr/bin/osascript", "-e", script],
                       capture_output=True, timeout=10, check=False)
        return True
    except Exception as e:  # noqa: BLE001
        logger.debug("desktop notification failed: %s", e)
        return False


def slack(message: str) -> bool:
    from config import SLACK_APPROVAL_NOTIFY_EMAIL
    if not SLACK_APPROVAL_NOTIFY_EMAIL:
        return False
    try:
        from utils.tool_runner import ToolRunner
        ToolRunner().execute("send_slack_dm", {
            "email": SLACK_APPROVAL_NOTIFY_EMAIL, "message": message,
        })
        return True
    except Exception as e:  # noqa: BLE001
        logger.debug("slack notification failed: %s", e)
        return False


def human_needed(task_id: str, question: str, reason: str = "needs your input") -> dict:
    """Notify every configured channel that *task_id* needs a human."""
    title = f"Agent task {task_id} {reason}"
    sent = {
        "desktop": desktop(title, question),
        "slack": slack(f":raising_hand: *{title}*\n{question}"),
    }
    logger.info("[%s] human notified (%s): %s", task_id,
                ", ".join(k for k, v in sent.items() if v) or "no out-of-band channel",
                question[:160])
    return sent
