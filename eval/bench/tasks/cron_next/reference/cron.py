from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_MONTHS = {n: i for i, n in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
_DAYS = {n: i for i, n in enumerate("SUN MON TUE WED THU FRI SAT".split())}
_FIELDS = ((0, 59, {}), (0, 23, {}), (1, 31, {}), (1, 12, _MONTHS), (0, 7, _DAYS))
_YEARS = 8


def _number(text: str) -> int:
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError(f"invalid number: {text!r}")
    return int(text)


def _parse_field(text: str, lo: int, hi: int, names: dict) -> set[int]:
    def value(s):
        v = names[s.upper()] if s.upper() in names else _number(s)
        if not lo <= v <= hi:
            raise ValueError(f"value out of range: {s!r}")
        return v

    out = set()
    for item in text.split(","):
        base, slash, step_text = item.partition("/")
        step = _number(step_text) if slash else 1
        if step < 1:
            raise ValueError(f"step must be at least 1: {item!r}")
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, _, b = base.partition("-")
            start, end = value(a), value(b)
            if names is _DAYS and end == 0:
                end = 7
            if start > end:
                raise ValueError(f"backwards range: {item!r}")
        elif slash:
            raise ValueError(f"a step needs * or a range: {item!r}")
        else:
            start = end = value(base)
        if base == "*" and names is _DAYS:
            end = 6
        out.update(range(start, end + 1, step))
    return {v % 7 for v in out} if names is _DAYS else out


def next_fire(expr: str, after: datetime) -> datetime | None:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"expected 5 fields: {expr!r}")
    minutes, hours, doms, months, dows = (
        _parse_field(p, *spec) for p, spec in zip(parts, _FIELDS))
    dom_any, dow_any = parts[2] == "*", parts[4] == "*"
    times = [(h, m) for h in sorted(hours) for m in sorted(minutes)]

    tz = after.tzinfo
    instant = after.astimezone(timezone.utc) if tz else after
    day = after.date()
    last = day + timedelta(days=366 * _YEARS)
    try:
        limit = after.replace(year=after.year + _YEARS, tzinfo=None)
    except ValueError:      # 29 February
        limit = after.replace(year=after.year + _YEARS, day=28, tzinfo=None)
    while day <= last:
        dom_ok, dow_ok = day.day in doms, day.isoweekday() % 7 in dows
        if dom_any or dow_any:
            matches = dom_ok and dow_ok
        else:
            matches = dom_ok or dow_ok
        if day.month in months and matches:
            for h, m in times:
                t = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
                if t.replace(tzinfo=None) > limit:
                    return None
                if tz is None:
                    if t > after:
                        return t
                    continue
                utc = t.astimezone(timezone.utc)
                if utc > instant and utc.astimezone(tz).replace(tzinfo=None) == t.replace(tzinfo=None):
                    return t
        day += timedelta(days=1)
    return None
