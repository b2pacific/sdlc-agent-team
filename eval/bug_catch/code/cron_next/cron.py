"""Compute when a 5-field cron expression fires next (standard library only)."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

__all__ = ["next_fire"]

_HORIZON_YEARS = 8
_EPOCH = datetime(1970, 1, 1)
_MONTHS = {
    name: number
    for number, name in enumerate(
        "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), start=1
    )
}
_WEEKDAYS = {
    name: number for number, name in enumerate("SUN MON TUE WED THU FRI SAT".split())
}
# (label, lowest, highest, names)
_FIELDS = (
    ("minute", 0, 59, {}),
    ("hour", 0, 23, {}),
    ("day-of-month", 1, 31, {}),
    ("month", 1, 12, _MONTHS),
    ("day-of-week", 0, 7, _WEEKDAYS),
)
_ITEM = re.compile(
    r"(?:(?P<star>\*)|(?P<first>[0-9]+|[A-Za-z]+)(?:-(?P<last>[0-9]+|[A-Za-z]+))?)"
    r"(?:/(?P<step>[0-9]+))?"
)


def next_fire(expr: str, after: datetime) -> datetime | None:
    """Return the first time strictly after `after` at which `expr` fires.

    Returns None if nothing matches within 8 years, and raises ValueError if
    `expr` is invalid. For an aware `after`, fields match local wall-clock time:
    times skipped by a clock change do not fire, and repeated times fire only
    at their first occurrence.
    """
    minutes, hours, days, months, weekdays, either_day = _parse(expr)
    tz = after.tzinfo
    aware = after.utcoffset() is not None
    start = _wall_clock(after) if aware else after.replace(tzinfo=None)
    limit = _add_years(start, _HORIZON_YEARS)
    times = [time(hour, minute) for hour in sorted(hours) for minute in sorted(minutes)]

    for ordinal in range(start.toordinal(), limit.toordinal() + 1):
        day = date.fromordinal(ordinal)
        if day.month not in months:
            continue
        in_month = day.day in days
        in_week = day.isoweekday() % 7 in weekdays
        if not (in_month or in_week if either_day else in_month and in_week):
            continue
        for at in times:
            wall = datetime.combine(day, at)
            if wall <= start:
                continue
            if wall > limit:
                return None
            candidate = wall.replace(tzinfo=tz)  # fold=0: the first occurrence
            if aware and (
                # The first occurrence may precede an `after` that has fold=1.
                _instant(candidate) <= _instant(after)
                # A skipped local time comes back from UTC as a different one.
                or _wall_clock(candidate) != wall
            ):
                continue
            return candidate
    return None


def _parse(expr):
    fields = expr.split()
    if len(fields) != len(_FIELDS):
        raise ValueError(f"expected 5 cron fields, got {len(fields)}: {expr!r}")
    minutes, hours, days, months, weekdays = (
        _parse_field(text, *spec) for text, spec in zip(fields, _FIELDS)
    )
    # An unrestricted field contains every value, so "and" is right unless both
    # day fields are restricted.
    either_day = fields[2] != "*" and fields[4] != "*"
    return minutes, hours, days, months, {d % 7 for d in weekdays}, either_day


def _parse_field(text, label, low, high, names):
    values = set()
    for item in text.split(","):
        match = _ITEM.fullmatch(item)
        if match is None:
            raise ValueError(f"invalid {label} item {item!r}")
        star, first, last, step = match.group("star", "first", "last", "step")
        if star:
            start, end = low, high
        else:
            start = _parse_value(first, label, low, high, names)
            if last is None:
                if step is not None:
                    raise ValueError(f"{label} step needs '*' or a range: {item!r}")
                end = start
            else:
                end = _parse_value(last, label, low, high, names)
                if label == "day-of-week" and end == 0:
                    end = 7
                if start > end:
                    raise ValueError(f"{label} range goes backwards: {item!r}")
        stride = 1 if step is None else int(step)
        if stride < 1:
            raise ValueError(f"{label} step must be at least 1: {item!r}")
        values.update(range(start, end + 1, stride))
    return values


def _parse_value(token, label, low, high, names):
    value = int(token) if token.isdigit() else names.get(token.upper())
    if value is None or not low <= value <= high:
        raise ValueError(f"invalid {label} value {token!r}")
    return value


def _add_years(moment, years):
    if moment.year + years > datetime.max.year:
        return datetime.max
    try:
        return moment.replace(year=moment.year + years)
    except ValueError:  # 29 February in a non-leap year
        return moment.replace(year=moment.year + years, month=3, day=1)


def _instant(moment):
    """Real time of an aware datetime, as an offset that cannot overflow."""
    return moment.replace(tzinfo=None) - _EPOCH - moment.utcoffset()


def _wall_clock(moment):
    """Naive local time a clock really shows at the instant of `moment`.

    Differs from the fields of `moment` only if those were skipped locally.
    """
    try:
        # Via UTC, since astimezone() to the same tzinfo does nothing.
        moment = moment.astimezone(timezone.utc).astimezone(moment.tzinfo)
    except OverflowError:  # at the very edge of the datetime range
        pass
    return moment.replace(tzinfo=None, fold=0)
