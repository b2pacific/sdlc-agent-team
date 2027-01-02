import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from cron import next_fire

NY = ZoneInfo("America/New_York")
LHI = ZoneInfo("Australia/Lord_Howe")   # 30-minute daylight saving


def D(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M")


@pytest.mark.parametrize("expr,after,expected", [
    ("* * * * *", "2024-01-01 00:00", "2024-01-01 00:01"),
    ("0 0 1 1 *", "2024-01-01 00:00", "2025-01-01 00:00"),
    ("*/15 * * * *", "2024-01-01 00:46", "2024-01-01 01:00"),
    ("10-30/7 * * * *", "2024-01-01 00:25", "2024-01-01 01:10"),
    ("5,3,4 12 * * *", "2024-01-01 12:03", "2024-01-01 12:04"),
    ("  0\t9  * *   mon-FRI ", "2024-01-05 09:00", "2024-01-08 09:00"),
    ("0 0 31 * *", "2024-04-01 00:00", "2024-05-31 00:00"),
    ("0 0 * feb,Jun *", "2024-03-01 00:00", "2024-06-01 00:00"),
    # 2024-01-01 is a Monday
    ("0 0 * * 0", "2024-01-01 00:00", "2024-01-07 00:00"),
    ("0 0 * * 7", "2024-01-01 00:00", "2024-01-07 00:00"),
    ("0 0 * * FRI-SUN", "2024-01-06 00:00", "2024-01-07 00:00"),
    ("0 0 * * 5-0", "2024-01-07 00:00", "2024-01-12 00:00"),
    ("0 0 * * 0-0", "2024-01-01 00:00", "2024-01-02 00:00"),
    ("0 0 * * 6-7", "2024-01-07 00:00", "2024-01-13 00:00"),
    # both day fields restricted: either matches
    ("0 0 13 * FRI", "2024-01-01 00:00", "2024-01-05 00:00"),
    ("0 0 13 * FRI", "2024-01-12 00:00", "2024-01-13 00:00"),
    ("0 0 */2 * MON", "2024-01-07 00:00", "2024-01-08 00:00"),
    ("0 0 15 * */3", "2024-01-03 00:00", "2024-01-06 00:00"),
    ("0 0 15 * *", "2024-01-03 00:00", "2024-01-15 00:00"),
    ("0 0 * * */2", "2024-01-06 00:00", "2024-01-07 00:00"),
    ("0 0 29 2 *", "2024-03-01 00:00", "2028-02-29 00:00"),
    ("0 0 29 2 *", "2096-03-01 00:00", "2104-02-29 00:00"),
])
def test_naive(expr, after, expected):
    r = next_fire(expr, D(after))
    assert r == D(expected) and r.tzinfo is None


def test_seconds_are_dropped_and_strictly_after():
    assert next_fire("* * * * *", datetime(2024, 1, 1, 0, 0, 59, 999999)) == datetime(2024, 1, 1, 0, 1)
    assert next_fire("5 * * * *", datetime(2024, 1, 1, 0, 5, 0, 1)) == datetime(2024, 1, 1, 1, 5)


@pytest.mark.parametrize("expr", ["0 0 30 2 *", "0 0 31 2,4,6,9,11 *"])
def test_impossible_is_none_and_fast(expr):
    t = time.perf_counter()
    assert next_fire(expr, D("2024-01-01 00:00")) is None
    assert next_fire(expr, datetime(2024, 1, 1, tzinfo=NY)) is None
    assert time.perf_counter() - t < 2


@pytest.mark.parametrize("expr", [
    "", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * 32 * *",
    "* * * 0 *", "* * * 13 *", "* * * * 8", "5/10 * * * *", "*/0 * * * *", "30-10 * * * *",
    "1,,2 * * * *", ",1 * * * *", "-1 * * * *", "+1 * * * *", "1-2-3 * * * *", "*/x * * * *",
    "* * * FOO *", "* * * * JAN", "MON * * * *", "* * * */FEB *", "* * * * SAT-MON", "1- * * * *",
    "*/ * * * *", "* * * NOV-JAN *", "*/2/2 * * * *", "1.5 * * * *",
])
def test_invalid(expr):
    with pytest.raises(ValueError):
        next_fire(expr, D("2024-01-01 00:00"))


def check(expr, after, expected_utc):
    r = next_fire(expr, after)
    assert r.tzinfo is after.tzinfo
    assert r.astimezone(timezone.utc).replace(tzinfo=None) == D(expected_utc)
    return r


def test_skipped_local_time_does_not_fire():
    # New York: 2024-03-10 02:00 -> 03:00
    check("30 2 * * *", datetime(2024, 3, 9, 12, tzinfo=NY), "2024-03-11 06:30")
    check("*/30 * * * *", datetime(2024, 3, 10, 1, 30, tzinfo=NY), "2024-03-10 07:00")


def test_repeated_local_time_fires_once():
    # New York: 2024-11-03 02:00 -> 01:00
    r = check("30 1 * * *", datetime(2024, 11, 2, 12, tzinfo=NY), "2024-11-03 05:30")
    assert r.fold == 0
    check("30 1 * * *", datetime(2024, 11, 3, 1, 30, tzinfo=NY), "2024-11-04 06:30")


def test_after_inside_the_second_occurrence():
    # 01:10 the second time round: 01:30 has already fired at its first occurrence.
    after = datetime(2024, 11, 3, 1, 10, fold=1, tzinfo=NY)
    check("30 1 * * *", after, "2024-11-04 06:30")
    check("*/30 * * * *", after, "2024-11-03 07:00")
    # From the last first-occurrence slot, the next one is after the repeat.
    check("*/30 * * * *", datetime(2024, 11, 3, 1, 30, tzinfo=NY), "2024-11-03 07:00")


def test_half_hour_daylight_saving():
    # Lord Howe: 2024-10-06 02:00 -> 02:30 (+10:30 -> +11:00)
    check("15 2 * * *", datetime(2024, 10, 5, 12, tzinfo=LHI), "2024-10-06 15:15")
    check("30 2 * * *", datetime(2024, 10, 5, 12, tzinfo=LHI), "2024-10-05 15:30")


def test_fixed_offset_timezone():
    tz = timezone(timedelta(hours=5, minutes=30))
    check("0 0 * * *", datetime(2024, 1, 1, 12, tzinfo=tz), "2024-01-01 18:30")
