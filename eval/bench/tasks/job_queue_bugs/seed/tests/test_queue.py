import pytest

from jobqueue import Queue


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


def test_priority_order(clock):
    q = Queue(clock=clock)
    q.submit("low", priority=1)
    q.submit("high", priority=5)
    assert [q.claim().payload, q.claim().payload, q.claim()] == ["high", "low", None]


def test_complete(clock):
    q = Queue(clock=clock)
    job = q.submit("a")
    q.complete(q.claim())
    assert q.state(job) == "done"


def test_dead_after_max_attempts(clock):
    q = Queue(clock=clock, max_attempts=2)
    job = q.submit("a")
    q.fail(q.claim())
    clock.now = 100
    q.fail(q.claim())
    assert q.state(job) == "dead"


def test_dedup(clock):
    q = Queue(clock=clock)
    first = q.submit("a", dedup_key="k")
    assert q.submit("a", dedup_key="k") == first
    q.complete(q.claim())
    assert q.submit("a", dedup_key="k") != first
