from __future__ import annotations
"""
Minimal 5-field cron expression parser.

Field order: minute(0-59) hour(0-23) day-of-month(1-31) month(1-12) day-of-week(0-6, 0=Monday)

Supported syntax per field:
  *        all values
  5        exact value
  1-5      range (inclusive)
  */15     step over all values
  1-5/2    step over a range
  1,3,5    comma-separated list
"""

from datetime import datetime, timedelta, timezone


def _parse_field(field: str, min_val: int, max_val: int) -> set:
    values = set()
    for part in field.split(","):
        part = part.strip()
        step = 1

        if "/" in part:
            part, step_str = part.split("/", 1)
            step = int(step_str)

        if part == "*":
            lo, hi = min_val, max_val
        elif "-" in part:
            lo_str, hi_str = part.split("-", 1)
            lo, hi = int(lo_str), int(hi_str)
        else:
            lo = hi = int(part)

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
    """
    Compute the next fire time for a 5-field cron expression.

    Brute-force minute-by-minute scan up to 366 days ahead.
    Raises ValueError if no match is found within 366 days.
    """
    fields = cron_expr.strip().split()
    if len(fields) != 5:
        raise ValueError(f"Expected 5 cron fields, got {len(fields)}: {cron_expr!r}")

    minutes  = _parse_field(fields[0], 0, 59)
    hours    = _parse_field(fields[1], 0, 23)
    dom      = _parse_field(fields[2], 1, 31)
    months   = _parse_field(fields[3], 1, 12)
    dow      = _parse_field(fields[4], 0, 6)

    if after is None:
        after = datetime.now(timezone.utc)

    # Advance to the next minute boundary (don't fire in the current minute)
    candidate = after.replace(second=0, microsecond=0) + timedelta(minutes=1)

    limit = candidate + timedelta(days=366)
    while candidate < limit:
        if (candidate.month in months
                and candidate.day in dom
                and candidate.weekday() in dow
                and candidate.hour in hours
                and candidate.minute in minutes):
            return candidate
        candidate += timedelta(minutes=1)

    raise ValueError(f"No cron match found within 366 days for expression: {cron_expr!r}")
