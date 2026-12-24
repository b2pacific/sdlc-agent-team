import random
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from cron import next_fire

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
D = datetime


@pytest.mark.parametrize(
    "expr, after, expected",
    [
        ("* * * * *", D(2024, 1, 1, 0, 0), D(2024, 1, 1, 0, 1)),
        ("* * * * *", D(2024, 1, 1, 0, 0, 59, 999999), D(2024, 1, 1, 0, 1)),
        ("  0\t12 \n * *   * ", D(2024, 1, 1, 12), D(2024, 1, 2, 12)),
        ("0 0 1 1 *", D(2024, 12, 31, 23, 59, 59), D(2025, 1, 1)),
        ("*/20 * * * *", D(2024, 1, 1, 0, 41), D(2024, 1, 1, 1, 0)),
        ("10-30/15 * * * *", D(2024, 1, 1, 0, 10), D(2024, 1, 1, 0, 25)),
        ("5,50 3 * * *", D(2024, 1, 1, 3, 5), D(2024, 1, 1, 3, 50)),
        ("0 0 1 feb-Mar *", D(2024, 2, 1), D(2024, 3, 1)),
        # 2024-01-01 is a Monday
        ("0 0 * * 0", D(2024, 1, 1), D(2024, 1, 7)),
        ("0 0 * * 7", D(2024, 1, 1), D(2024, 1, 7)),
        ("0 0 * * FRI-SUN", D(2024, 1, 1), D(2024, 1, 5)),
        ("0 0 * * 5-0", D(2024, 1, 6), D(2024, 1, 7)),
        ("0 0 * * 5-0", D(2024, 1, 7), D(2024, 1, 12)),
        ("0 0 * * sun-Tue", D(2024, 1, 2), D(2024, 1, 7)),
        ("0 0 * * 7-0", D(2024, 1, 1), D(2024, 1, 7)),
        # either day field matches when both are restricted
        ("0 0 13 * FRI", D(2024, 1, 1), D(2024, 1, 5)),
        ("0 0 13 * FRI", D(2024, 1, 12), D(2024, 1, 13)),
        ("0 0 */2 * MON", D(2024, 1, 7), D(2024, 1, 8)),
        ("0 0 13 * *", D(2024, 1, 1), D(2024, 1, 13)),
        ("0 0 13 * */1", D(2024, 1, 1), D(2024, 1, 2)),
        # leap days and the 8-year horizon
        ("0 0 29 2 *", D(2096, 2, 29), D(2104, 2, 29)),
        ("0 0 29 2 *", D(2096, 3, 1), D(2104, 2, 29)),
        ("0 0 29 2 *", D(2092, 2, 29), D(2096, 2, 29)),
        ("0 0 30 2 *", D(2024, 1, 1), None),
        ("0 0 31 4,6 *", D(2024, 1, 1), None),
        # edges of the datetime range
        ("* * * * *", datetime.max, None),
        ("0 0 1 1 *", D(9999, 6, 1), None),
        ("* * * * *", datetime.min, D(1, 1, 1, 0, 1)),
    ],
)
def test_naive(expr, after, expected):
    result = next_fire(expr, after)
    assert result == expected
    assert result is None or result.tzinfo is None


@pytest.mark.parametrize(
    "expr",
    [
        "", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *",
        "* * 32 * *", "* * * 0 *", "* * * 13 *", "* * * * 8", "5/10 * * * *",
        "*/0 * * * *", "1-5/0 * * * *", "*/ * * * *", "/5 * * * *", "*/5/5 * * * *",
        "30-10 * * * *", "* * * DEC-JAN *", "* * * * SAT-MON", "* * * * 7-1",
        "1,,2 * * * *", ",1 * * * *", "1, * * * *", "+1 * * * *", "-1 * * * *",
        "*/+2 * * * *", "1-2-3 * * * *", "1- * * * *", "*-5 * * * *", "** * * * *",
        "* * * FOO *", "* * * JANUARY *", "* * * MON *", "* * * * JAN", "JAN * * * *",
        "* * * */FEB *", "* * * * MON/2", "1.5 * * * *", "1_0 * * * *",
        "١ * * * *", "* * * * ſun", "@daily", "? * * * *",
    ],
)  # fmt: skip
def test_invalid(expr):
    with pytest.raises(ValueError):
        next_fire(expr, D(2024, 1, 1))


def test_aware_keeps_tzinfo():
    result = next_fire("0 9 * * *", D(2024, 1, 1, 10, tzinfo=NY))
    assert result.tzinfo is NY
    assert result.replace(tzinfo=None) == D(2024, 1, 2, 9)


@pytest.mark.parametrize(
    "expr, after, expected",
    [
        # New York 2024-03-10: 02:00-03:00 is skipped
        ("30 2 * * *", D(2024, 3, 9, 12), D(2024, 3, 11, 2, 30)),
        ("30 2,4 * * *", D(2024, 3, 10), D(2024, 3, 10, 4, 30)),
        ("* * * * *", D(2024, 3, 10, 1, 59), D(2024, 3, 10, 3, 0)),
        # `after` itself skipped: 02:30 is really 03:30 (fold=0) or 01:30 (fold=1)
        ("*/15 * * * *", D(2024, 3, 10, 2, 30), D(2024, 3, 10, 3, 45)),
        ("*/15 * * * *", D(2024, 3, 10, 2, 30, fold=1), D(2024, 3, 10, 1, 45)),
        # New York 2024-11-03: 01:00-02:00 happens twice
        ("30 1 * * *", D(2024, 11, 3), D(2024, 11, 3, 1, 30)),
        ("30 1 * * *", D(2024, 11, 3, 1, 30), D(2024, 11, 4, 1, 30)),
        ("30 1 * * *", D(2024, 11, 3, 1, 10, fold=1), D(2024, 11, 4, 1, 30)),
        ("* * * * *", D(2024, 11, 3, 1, 59), D(2024, 11, 3, 2, 0)),
        ("* * * * *", D(2024, 11, 3, 1, 10, fold=1), D(2024, 11, 3, 2, 0)),
    ],
)
def test_daylight_saving(expr, after, expected):
    result = next_fire(expr, after.replace(tzinfo=NY))
    assert result.replace(tzinfo=None) == expected
    assert result.fold == 0


def test_whole_day_skipped():
    apia = ZoneInfo("Pacific/Apia")  # had no 2011-12-30
    result = next_fire("0 12 * * *", D(2011, 12, 29, 12, tzinfo=apia))
    assert result.replace(tzinfo=None) == D(2011, 12, 31, 12)


@pytest.mark.parametrize("hours", [-12, 12])
def test_aware_range_edges(hours):
    tz = timezone(timedelta(hours=hours))
    assert next_fire("* * * * *", datetime.max.replace(tzinfo=tz)) is None
    first = next_fire("* * * * *", datetime.min.replace(tzinfo=tz))
    assert first == D(1, 1, 1, 0, 1, tzinfo=tz)


@pytest.mark.parametrize(
    "zone, start",
    [
        ("America/New_York", D(2024, 3, 9, 12)),
        ("America/New_York", D(2024, 11, 2, 12)),
        ("Australia/Lord_Howe", D(2024, 4, 6)),  # 30-minute shift
        ("Australia/Lord_Howe", D(2024, 10, 5)),
        ("America/Havana", D(2024, 11, 2, 12)),
        ("America/Sao_Paulo", D(2018, 2, 17, 12)),  # falls back over midnight
        ("America/Sao_Paulo", D(2018, 11, 3, 12)),  # midnight skipped
    ],
)
def test_matches_minute_by_minute_scan(zone, start):
    """Compare with walking real time and reading the local clock."""
    tz = ZoneInfo(zone)
    rng = random.Random(1)
    ticks = [start.replace(tzinfo=UTC) + timedelta(minutes=i) for i in range(4 * 1440)]
    local = [(tick, tick.astimezone(tz)) for tick in ticks]
    for _ in range(60):
        minute, hour = rng.choice([0, 15, 30, 45]), rng.choice([23, 0, 1, 2, 3])
        after = rng.choice(ticks[: 2 * 1440]) + timedelta(seconds=rng.randrange(60))
        expected = next(
            wall
            for tick, wall in local
            if tick > after and (wall.hour, wall.minute, wall.fold) == (hour, minute, 0)
        )
        result = next_fire(f"{minute} {hour} * * *", after.astimezone(tz))
        assert result.astimezone(UTC) == expected.astimezone(UTC)


@pytest.mark.parametrize("tz", [None, NY])
@pytest.mark.parametrize("expr", ["* * 30 2 *", "* * 29 2 *", "59 23 31 12 *"])
def test_fast(expr, tz):
    began = time.perf_counter()
    next_fire(expr, D(2096, 12, 31, 23, 59, tzinfo=tz))
    assert time.perf_counter() - began < 0.5
