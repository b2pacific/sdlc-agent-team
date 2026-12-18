"""Out-of-band notifications for when a task genuinely needs a human.

The chat UI only reaches someone who has it open. When a task parks in
``needs_input`` (or an unattended timeout fires), also show a macOS desktop
notification when ``NOTIFY_DESKTOP`` is true. Other systems have no out-of-band
channel yet: the question waits in the chat UI.

Best effort and non-blocking for the pipeline: failures are logged, never raised.
"""
from __future__ import annotations

import logging
import subprocess
import sys

logger = logging.getLogger(__name__)


def _applescript_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def desktop(subtitle: str, message: str) -> bool:
    """macOS notification titled with NOTIFY_SENDER_NAME so the sender is clear.

    (macOS shows the posting app, "Script Editor", as the source of osascript
    notifications; that label can't be changed without a dedicated app.)
    """
    from config import NOTIFY_DESKTOP, NOTIFY_SENDER_NAME
    if not NOTIFY_DESKTOP or sys.platform != "darwin":
        return False
    script = (f"display notification {_applescript_str(message[:240])} "
              f"with title {_applescript_str(NOTIFY_SENDER_NAME[:60])} "
              f"subtitle {_applescript_str(subtitle[:80])}")
    try:
        subprocess.run(["/usr/bin/osascript", "-e", script],
                       capture_output=True, timeout=10, check=False)
        return True
    except Exception as e:  # noqa: BLE001
        logger.debug("desktop notification failed: %s", e)
        return False


def human_needed(task_id: str, question: str, reason: str = "needs your input") -> dict:
    """Notify every configured channel that *task_id* needs a human."""
    subtitle = f"Task {task_id} {reason}"
    sent = {
        "desktop": desktop(subtitle, question),
    }
    logger.info("[%s] human notified (%s): %s", task_id,
                ", ".join(k for k, v in sent.items() if v) or "no out-of-band channel",
                question[:160])
    return sent
