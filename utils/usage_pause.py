"""Global pause when the LLM account hits its usage limit.

A subscription usage limit ("You've hit your 5-hour limit · resets 11pm
(Asia/Calcutta)") arrives as ordinary assistant text. It used to be treated as
a broken answer: stages failed, retried, escalated, the tech-lead decider
failed too, and the human got a notification — for every queued task.

Instead, ``utils.llm_client`` calls ``trip()`` the moment it recognises the
message. While tripped:
- the orchestrator dispatches nothing;
- a stage that ran while the pause tripped is not failed or escalated; the
  executor re-queues the task to resume at that stage (``tripped_since``),
  whatever the agent did with the error internally.
The pause ends at the stated reset time (plus a small buffer), or after
``USAGE_LIMIT_FALLBACK_PAUSE_MIN`` when the message has no parseable time.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_paused_until: float = 0.0     # epoch seconds
_last_trip: float = 0.0        # epoch seconds of the most recent trip
_message: str = ""

# Short messages only, so an answer *about* rate limits never trips it.
_LIMIT_RE = re.compile(
    r"(you've hit your [^.\n]{0,40}limit|usage limit (?:reached|exceeded)|"
    r"limit\s*[·•-]\s*resets\b|claude ai usage limit)",
    re.IGNORECASE,
)
_RESET_RE = re.compile(
    r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:\(([^)]+)\))?",
    re.IGNORECASE,
)
_BUFFER_SEC = 120


def looks_like_usage_limit(text: str) -> bool:
    return bool(text) and len(text) < 400 and bool(_LIMIT_RE.search(text))


def parse_reset(text: str, now: datetime | None = None) -> float | None:
    """Epoch seconds of the next stated reset time, or None if unparseable."""
    m = _RESET_RE.search(text or "")
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    tz = None
    if m.group(4):
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(m.group(4).strip())
        except Exception:  # noqa: BLE001 — unknown zone: fall back to local time
            tz = None
    now = now or (datetime.now(tz) if tz else datetime.now().astimezone())
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target.timestamp()


def trip(message: str) -> float:
    """Pause all LLM work until the stated reset. Returns the resume epoch."""
    from config import USAGE_LIMIT_FALLBACK_PAUSE_MIN
    global _paused_until, _last_trip, _message
    reset = parse_reset(message)
    until = (reset + _BUFFER_SEC) if reset else time.time() + USAGE_LIMIT_FALLBACK_PAUSE_MIN * 60
    with _lock:
        _last_trip = time.time()
        if until > _paused_until:
            _paused_until = until
            _message = message.strip()[:200]
            logger.warning(
                "LLM usage limit reached (%r) — pausing all agent work until %s",
                _message, datetime.fromtimestamp(until).astimezone().isoformat(timespec="minutes"),
            )
        return _paused_until


def is_paused() -> bool:
    with _lock:
        return time.time() < _paused_until


def paused_until() -> float:
    with _lock:
        return _paused_until


def tripped_since(t: float) -> bool:
    """True if the limit was hit at or after epoch *t* (e.g. a stage's start)."""
    with _lock:
        return _last_trip >= t


def status() -> dict:
    with _lock:
        return {"paused": time.time() < _paused_until, "until": _paused_until,
                "message": _message}


def reset_for_tests() -> None:
    global _paused_until, _last_trip, _message
    with _lock:
        _paused_until = _last_trip = 0.0
        _message = ""
