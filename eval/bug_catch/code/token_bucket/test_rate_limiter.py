import time

import pytest

from rate_limiter import TokenBucket


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.mark.parametrize("capacity", [0, -1, 1.5, True, "5", None])
def test_invalid_capacity(capacity):
    with pytest.raises(ValueError):
        TokenBucket(capacity, 1)


@pytest.mark.parametrize("rate", [-1, -0.001, float("nan"), float("inf")])
def test_invalid_refill_rate(rate):
    with pytest.raises(ValueError):
        TokenBucket(1, rate)


@pytest.mark.parametrize("tokens", [0, -1, -0.5, float("nan")])
def test_invalid_tokens_consume_nothing(clock, tokens):
    bucket = TokenBucket(5, 1, clock)
    with pytest.raises(ValueError):
        bucket.allow(tokens)
    assert bucket.available() == 5


def test_starts_full_and_drains(clock):
    bucket = TokenBucket(3, 1, clock)
    assert isinstance(bucket.available(), float)
    assert bucket.available() == 3
    assert [bucket.allow() for _ in range(4)] == [True, True, True, False]
    assert bucket.available() == 0


def test_denied_request_consumes_nothing(clock):
    bucket = TokenBucket(5, 1, clock)
    assert bucket.allow(3)
    assert not bucket.allow(3)
    assert bucket.available() == 2
    assert bucket.allow(2)


def test_request_larger_than_capacity_is_denied(clock):
    bucket = TokenBucket(5, 1, clock)
    clock.advance(100)
    assert not bucket.allow(6)
    assert bucket.available() == 5


def test_fractional_refill_accumulates(clock):
    bucket = TokenBucket(2, 0.5, clock)
    assert bucket.allow(2)
    clock.advance(1)
    assert bucket.available() == 0.5
    assert not bucket.allow()
    clock.advance(1)
    assert bucket.allow()
    assert bucket.available() == 0


def test_polling_does_not_accumulate_rounding_error():
    clock = FakeClock(0.0)
    bucket = TokenBucket(1, 1, clock)
    assert bucket.allow()
    for i in range(1, 1000):
        clock.now = i / 1000
        assert not bucket.allow()
    clock.now = 1.0
    assert bucket.allow()


def test_refill_is_capped_and_idle_time_is_not_banked(clock):
    bucket = TokenBucket(5, 2, clock)
    clock.advance(1000)
    assert bucket.available() == 5
    assert bucket.allow(5)
    assert bucket.available() == 0
    clock.advance(1)
    assert bucket.available() == 2
    clock.advance(1000)
    assert bucket.available() == 5


def test_zero_refill_rate_never_refills(clock):
    bucket = TokenBucket(1, 0, clock)
    assert bucket.allow()
    clock.advance(1e6)
    assert bucket.available() == 0
    assert not bucket.allow()


def test_backwards_clock_does_not_remove_tokens(clock):
    bucket = TokenBucket(5, 1, clock)
    assert bucket.allow(2)
    clock.advance(-10)
    assert bucket.available() == 3


def test_default_monotonic_clock():
    bucket = TokenBucket(1, 50)
    assert bucket.allow()
    time.sleep(0.05)
    assert bucket.allow()
