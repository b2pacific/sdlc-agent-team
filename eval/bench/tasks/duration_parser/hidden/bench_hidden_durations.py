import pytest
from durations import format_duration, parse_duration


@pytest.mark.parametrize("s,expected", [
    ("45s", 45), ("2d", 172800), ("1h30m", 5400), ("1d2h3m4s", 93784),
    ("0s", 0), ("  10m  ", 600), ("1H30M", 5400), ("90m", 5400),
])
def test_parse_valid(s, expected):
    assert parse_duration(s) == expected


@pytest.mark.parametrize("s", [
    "", "   ", "10", "h", "1x", "30m1h", "1h1h", "1h 30m", "-5s", "1.5h", "+3m",
])
def test_parse_invalid(s):
    with pytest.raises(ValueError):
        parse_duration(s)


@pytest.mark.parametrize("n,expected", [
    (0, "0s"), (45, "45s"), (5400, "1h30m"), (93784, "1d2h3m4s"), (86400, "1d"), (3601, "1h1s"),
])
def test_format(n, expected):
    assert format_duration(n) == expected


def test_format_negative():
    with pytest.raises(ValueError):
        format_duration(-1)


@pytest.mark.parametrize("n", [0, 1, 59, 61, 3599, 3600, 86399, 90061, 1000000])
def test_round_trip(n):
    assert parse_duration(format_duration(n)) == n
