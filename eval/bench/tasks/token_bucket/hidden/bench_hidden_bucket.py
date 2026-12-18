import pytest
from rate_limiter import TokenBucket


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_starts_full():
    b = TokenBucket(5, 1.0, clock=Clock())
    assert b.available() == pytest.approx(5.0)


def test_consumes_and_denies_when_empty():
    b = TokenBucket(2, 0.0, clock=Clock())
    assert b.allow() and b.allow()
    assert b.allow() is False


def test_denied_request_consumes_nothing():
    b = TokenBucket(3, 0.0, clock=Clock())
    assert b.allow(2)
    assert b.allow(2) is False
    assert b.available() == pytest.approx(1.0)


def test_refills_fractionally_over_time():
    clk = Clock()
    b = TokenBucket(10, 2.0, clock=clk)
    assert b.allow(10)
    clk.t += 1.25
    assert b.available() == pytest.approx(2.5)
    assert b.allow(2) and b.allow() is False


def test_refill_capped_at_capacity():
    clk = Clock()
    b = TokenBucket(4, 10.0, clock=clk)
    b.allow(4)
    clk.t += 100
    assert b.available() == pytest.approx(4.0)


def test_multi_token_allow():
    b = TokenBucket(5, 0.0, clock=Clock())
    assert b.allow(5) and b.available() == pytest.approx(0.0)


@pytest.mark.parametrize("cap,rate", [(0, 1.0), (-1, 1.0), (5, -0.1)])
def test_invalid_construction(cap, rate):
    with pytest.raises(ValueError):
        TokenBucket(cap, rate, clock=Clock())


@pytest.mark.parametrize("n", [0, -1])
def test_invalid_tokens(n):
    b = TokenBucket(5, 1.0, clock=Clock())
    with pytest.raises(ValueError):
        b.allow(n)
