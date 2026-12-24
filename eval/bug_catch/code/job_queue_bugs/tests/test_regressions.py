"""Regression tests for the reported production problems; README.md is the spec."""
import pytest

from jobqueue import LeaseLost, Queue
from jobqueue.backoff import delay


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


# -- 1. ordering never looks at payloads ------------------------------------
def test_dict_payloads_keep_submission_order_also_after_retry(clock):
    q = Queue(clock=clock)
    ids = [q.submit({"n": n}) for n in (3, 1, 2)]
    leases = [q.claim() for _ in ids]
    assert [lease.job_id for lease in leases] == ids
    for lease in reversed(leases):
        q.fail(lease)           # equal ready_at: the waiting heap ties too
    clock.now = 1
    assert [q.claim().job_id for _ in ids] == ids


def test_retried_job_goes_before_later_submissions(clock):
    q = Queue(clock=clock)
    first = q.submit("z")
    q.fail(q.claim())
    second = q.submit("a")
    clock.now = 1
    assert [q.claim().job_id, q.claim().job_id] == [first, second]


# -- 2. stale leases --------------------------------------------------------
@pytest.mark.parametrize("action", ["complete", "fail", "heartbeat"])
def test_slow_worker_cannot_touch_second_workers_job(clock, action):
    q = Queue(clock=clock, lease_seconds=10)
    job = q.submit("a")
    slow = q.claim()
    clock.now = 11
    second = q.claim()
    assert second.attempt == 2
    with pytest.raises(LeaseLost):
        getattr(q, action)(slow)
    assert q.state(job) == "leased"
    q.complete(second)
    assert q.state(job) == "done"


@pytest.mark.parametrize("action", ["complete", "fail", "heartbeat"])
def test_expired_lease_is_lost_even_if_unclaimed(clock, action):
    q = Queue(clock=clock, lease_seconds=10)
    job = q.submit("a")
    lease = q.claim()
    clock.now = 10              # exactly expires_at
    with pytest.raises(LeaseLost):
        getattr(q, action)(lease)
    assert q.state(job) == "waiting"


def test_heartbeat_extends_from_now(clock):
    q = Queue(clock=clock, lease_seconds=10)
    job = q.submit("a")
    lease = q.claim()
    for now in (6, 12, 18):
        clock.now = now
        assert q.heartbeat(lease).expires_at == now + 10
    clock.now = 27.5
    assert q.state(job) == "leased"
    clock.now = 28
    assert q.state(job) == "waiting"


# -- 3. crashing workers ----------------------------------------------------
def test_crashing_job_backs_off_and_dies(clock):
    q = Queue(clock=clock, lease_seconds=10, max_attempts=3)
    job = q.submit("a", dedup_key="k")
    for attempt, start in ((1, 0), (2, 11), (3, 23)):   # waits of 1 and 2
        clock.now = start - 0.5
        if attempt > 1:
            assert q.claim() is None
        clock.now = start
        assert q.claim().attempt == attempt
    clock.now = 33
    assert q.submit("b", dedup_key="k") != job
    assert q.state(job) == "dead"
    assert q.cancel(job) is False


def test_backoff_starts_when_lease_expired_not_when_noticed(clock):
    q = Queue(clock=clock, lease_seconds=10, base_delay=5)
    q.submit("a")
    q.claim()
    clock.now = 12
    assert q.claim() is None
    clock.now = 15
    assert q.claim().attempt == 2


def test_queries_follow_the_clock_without_claim(clock):
    q = Queue(clock=clock, lease_seconds=10, max_attempts=2)
    q.submit("a")
    q.claim()

    def only():
        return [state for state, count in q.stats().items() if count]

    seen = []
    for clock.now in (9, 10, 11):
        seen += only()
    assert seen == ["leased", "waiting", "ready"]
    q.claim()
    clock.now = 21
    assert only() == ["dead"]


# -- 4. dedup keys ----------------------------------------------------------
@pytest.mark.parametrize("stage", ["ready", "leased", "waiting"])
def test_cancel_frees_key_and_revokes_lease(clock, stage):
    q = Queue(clock=clock)
    job = q.submit("a", dedup_key="k")
    lease = q.claim() if stage != "ready" else None
    if stage == "waiting":
        q.fail(lease)
    assert q.state(job) == stage
    assert q.cancel(job) is True
    assert q.cancel(job) is False
    new = q.submit("b", dedup_key="k")
    assert new != job
    if lease:
        with pytest.raises(LeaseLost):
            q.complete(lease)
    clock.now = 100
    assert q.claim().job_id == new
    assert q.claim() is None
    assert q.state(job) == "cancelled"
    assert q.submit("c", dedup_key="k") == new


def test_dead_job_frees_key(clock):
    q = Queue(clock=clock, max_attempts=1)
    job = q.submit("a", dedup_key="k")
    q.fail(q.claim())
    assert q.state(job) == "dead"
    assert q.submit("a", dedup_key="k") != job


# -- 5. backoff -------------------------------------------------------------
def test_waits_double_up_to_the_maximum(clock):
    q = Queue(clock=clock, base_delay=1, max_delay=5, max_attempts=6)
    job = q.submit("a")
    for wait in (1, 2, 4, 5, 5):
        q.fail(q.claim())
        clock.now += wait - 0.5
        assert q.state(job) == "waiting"
        clock.now += 0.5
        assert q.state(job) == "ready"


def test_delay_extremes():
    assert delay(5000, 0.5, 60) == 60   # 2 ** 4999 doesn't fit in a float
    assert delay(5000, 0.0, 60) == 0
    assert delay(1, 90, 60) == 60


# -- 6. payload isolation ---------------------------------------------------
def test_payload_changes_never_reach_the_queue(clock):
    q = Queue(clock=clock)
    original = {"items": [1]}
    q.submit(original)
    original["items"].append("submitter")
    lease = q.claim()
    lease.payload["items"].append("worker")
    renewed = q.heartbeat(lease)
    assert renewed.payload == {"items": [1]}
    renewed.payload["items"].append("worker")
    q.fail(renewed)
    clock.now = 1
    assert q.claim().payload == {"items": [1]}
