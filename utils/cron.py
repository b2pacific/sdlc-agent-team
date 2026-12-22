from __future__ import annotations
"""
Minimal 5-field cron expression parser, in the computer's local time.

Field order: minute(0-59) hour(0-23) day-of-month(1-31) month(1-12) day-of-week(0-7)

Follows the usual cron rules: Sunday is 0 or 7 and Monday is 1; months and
weekdays may be names (jan, mon); and when both day fields are restricted, a day
that matches either one counts.

Supported syntax per field:
  *        all values
  5        exact value
  1-5      range (inclusive)
  */15     step over all values
  1-5/2    step over a range
  1,3,5    comma-separated list
"""

from datetime import datetime, timedelta, timezone

_MONTHS = {n: i for i, n in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_DAYS = {n: i for i, n in enumerate("sun mon tue wed thu fri sat".split())}
_MAX_DAYS = 366 * 8     # far enough for 29 February across a skipped leap year


def _parse_field(field: str, min_val: int, max_val: int, names: dict | None = None) -> set:
    def number(text: str) -> int:
        value = (names or {}).get(text.lower())
        value = int(text) if value is None else value
        if not min_val <= value <= max_val:
            raise ValueError(f"{text!r} is outside {min_val}-{max_val}")
        return value

    values = set()
    for part in field.split(","):
        part, _, step_str = part.strip().partition("/")
        step = int(step_str) if step_str else 1
        if step < 1:
            raise ValueError(f"step must be at least 1: {field!r}")

        if part == "*":
            lo, hi = min_val, max_val
        elif "-" in part:
            lo, hi = (number(p) for p in part.split("-", 1))
            if names is _DAYS and hi == 0:      # fri-sun
                hi = 7
            if lo > hi:
                raise ValueError(f"range runs backwards: {part!r}")
        else:
            lo = number(part)
            hi = max_val if step_str else lo

        values.update(range(lo, hi + 1, step))

    return values


def is_valid_cron(cron_expr: str) -> bool:
    """Return True if the cron expression is parseable."""
    try:
        next_cron_time(cron_expr)
        return True
    except Exception:
        return False


def next_cron_time(cron_expr: str, after: datetime = None) -> datetime:
    """The next time *cron_expr* fires after *after* (default: now), in UTC.

    The fields are read as local time, so "0 9 * * *" stays 9 in the morning
    across daylight-saving changes. Raises ValueError for an invalid expression
    or one that never matches.
    """
    fields = cron_expr.strip().split()
    if len(fields) != 5:
        raise ValueError(f"Expected 5 cron fields, got {len(fields)}: {cron_expr!r}")

    minutes = sorted(_parse_field(fields[0], 0, 59))
    hours = sorted(_parse_field(fields[1], 0, 23))
    dom = _parse_field(fields[2], 1, 31)
    months = _parse_field(fields[3], 1, 12, _MONTHS)
    dow = {d % 7 for d in _parse_field(fields[4], 0, 7, _DAYS)}
    either_day = not fields[2].startswith("*") and not fields[4].startswith("*")

    after = (after or datetime.now(timezone.utc)).astimezone(timezone.utc)
    first_day = after.astimezone().replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    for offset in range(_MAX_DAYS):
        day = first_day + timedelta(days=offset)
        in_dom, in_dow = day.day in dom, day.isoweekday() % 7 in dow
        if day.month not in months or not (
                (in_dom or in_dow) if either_day else (in_dom and in_dow)):
            continue
        for hour in hours:
            for minute in minutes:
                fires = day.replace(hour=hour, minute=minute).astimezone(timezone.utc)
                if fires > after:
                    return fires

    raise ValueError(f"No date ever matches the cron expression {cron_expr!r}")


def to_utc(when: str) -> str:
    """An ISO date and time as UTC. Without a timezone it means local time."""
    try:
        parsed = datetime.fromisoformat(when.strip())
    except (AttributeError, ValueError):
        raise ValueError(f"Not an ISO date and time: {when!r}") from None
    return parsed.astimezone(timezone.utc).isoformat()
