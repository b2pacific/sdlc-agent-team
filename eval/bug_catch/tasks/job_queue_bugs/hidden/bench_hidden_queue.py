import pytest

from jobqueue import LeaseLost, Queue, UnknownJob


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


def test_dict_payloads_with_equal_priority_are_fifo(clock):
    q = Queue(clock=clock)
    ids = [q.submit({"n": n}) for n in (3, 1, 2)]
    assert [q.claim().job_id for _ in ids] == ids


def test_comparable_payloads_are_fifo_too(clock):
    q = Queue(clock=clock)
    for p in "cab":
        q.submit(p)
    assert [q.claim().payload for _ in range(3)] == ["c", "a", "b"]


def test_dict_payloads_waiting_for_the_same_time(clock):
    q = Queue(clock=clock)
    ids = [q.submit({"n": n}) for n in (2, 1)]
    for lease in [q.claim(), q.claim()]:
        q.fail(lease)
    clock.now = 10
    assert [q.claim().job_id, q.claim().job_id] == ids


def test_submission_order_kept_after_retry(clock):
    q = Queue(clock=clock)
    first = q.submit({"a": 1})
    second = q.submit({"b": 1})
    q.fail(q.claim())
    clock.now = 10
    assert [q.claim().job_id, q.claim().job_id] == [first, second]


@pytest.mark.parametrize("op", ["complete", "fail", "heartbeat"])
def test_stale_lease_after_reclaim(clock, op):
    q = Queue(clock=clock, lease_seconds=10)
    job = q.submit("a")
    old = q.claim()
    clock.now = 50
    new = q.claim()
    assert (new.job_id, new.attempt) == (job, 2)
    with pytest.raises(LeaseLost):
        getattr(q, op)(old)
    assert q.state(job) == "leased"
    q.complete(new)
    assert q.state(job) == "done"


@pytest.mark.parametrize("op", ["complete", "fail", "heartbeat"])
def test_expired_lease_nobody_reclaimed(clock, op):
    q = Queue(clock=clock, lease_seconds=10)
    job = q.submit("a")
    lease = q.claim()
    clock.now = 10          # expired exactly now
    with pytest.raises(LeaseLost):
        getattr(q, op)(lease)
    assert q.state(job) == "waiting"
    clock.now = 11
    assert q.claim().attempt == 2


def test_heartbeat_extends_the_lease(clock):
    q = Queue(clock=clock, lease_seconds=10)
    q.submit("a")
    lease = q.claim()
    clock.now = 9
    renewed = q.heartbeat(lease)
    assert renewed.expires_at == 19
    clock.now = 18
    assert q.claim() is None
    q.complete(renewed)


def test_original_lease_object_still_valid_after_heartbeat(clock):
    q = Queue(clock=clock, lease_seconds=10)
    job = q.submit("a")
    lease = q.claim()
    clock.now = 9
    q.heartbeat(lease)
    clock.now = 15
    q.complete(lease)
    assert q.state(job) == "done"


def test_crashing_job_dies(clock):
    q = Queue(clock=clock, lease_seconds=10, max_attempts=3)
    job = q.submit("a", dedup_key="k")
    for attempt in (1, 2, 3):
        assert q.claim().attempt == attempt
        clock.now += 100
    assert q.claim() is None
    assert q.state(job) == "dead"
    assert q.submit("a", dedup_key="k") != job


def test_expiry_backoff_counts_from_expiry(clock):
    q = Queue(clock=clock, lease_seconds=10, base_delay=4)
    job = q.submit("a")
    q.claim()
    clock.now = 13.5        # expired at 10, retry at 14
    assert q.claim() is None
    assert q.state(job) == "waiting"
    clock.now = 14
    assert q.claim().attempt == 2


@pytest.mark.parametrize("finish", ["cancel", "fail", "expire", "complete"])
def test_key_is_free_after_any_finish(clock, finish):
    q = Queue(clock=clock, lease_seconds=10, max_attempts=1)
    job = q.submit("a", dedup_key="k")
    if finish == "cancel":
        assert q.cancel(job) is True
    else:
        lease = q.claim()
        if finish == "expire":
            clock.now = 10
        else:
            getattr(q, finish)(lease)
    again = q.submit("b", dedup_key="k")
    assert again != job
    assert q.claim().job_id == again


def test_finished_job_does_not_free_its_successors_key(clock):
    q = Queue(clock=clock)
    old = q.submit("a", dedup_key="k")
    q.cancel(old)
    new = q.submit("b", dedup_key="k")
    assert q.cancel(old) is False
    assert q.submit("c", dedup_key="k") == new


def test_key_is_held_while_waiting_and_leased(clock):
    q = Queue(clock=clock)
    job = q.submit("a", dedup_key="k")
    lease = q.claim()
    assert q.submit("a", dedup_key="k") == job
    q.fail(lease)
    assert q.submit("a", dedup_key="k") == job


def test_cancel_takes_the_lease_away(clock):
    q = Queue(clock=clock)
    job = q.submit("a")
    lease = q.claim()
    assert q.cancel(job) is True
    with pytest.raises(LeaseLost):
        q.complete(lease)
    assert q.state(job) == "cancelled"


def test_cancel_of_a_job_that_just_died_is_false(clock):
    q = Queue(clock=clock, lease_seconds=10, max_attempts=1)
    job = q.submit("a")
    q.claim()
    clock.now = 10
    assert q.cancel(job) is False
    assert q.state(job) == "dead"


def test_backoff_schedule(clock):
    q = Queue(clock=clock, max_attempts=10, base_delay=2, max_delay=10)
    q.submit("a")
    waits = []
    for _ in range(6):
        q.fail(q.claim())
        start = clock.now
        while q.stats()["ready"] == 0 and clock.now < start + 100:
            clock.now += 0.5
        waits.append(clock.now - start)
    assert waits == [2, 4, 8, 10, 10, 10]


def test_base_delay_above_max_delay(clock):
    q = Queue(clock=clock, base_delay=100, max_delay=5)
    q.submit("a")
    q.fail(q.claim())
    clock.now = 5
    assert q.claim() is not None


def test_payload_is_isolated(clock):
    q = Queue(clock=clock)
    mine = {"items": [1]}
    q.submit(mine)
    mine["items"].append(2)
    lease = q.claim()
    assert lease.payload == {"items": [1]}
    lease.payload["items"].append(3)
    renewed = q.heartbeat(lease)
    assert renewed.payload == {"items": [1]}
    renewed.payload["items"].append(4)
    q.fail(renewed)
    clock.now = 10
    assert q.claim().payload == {"items": [1]}


def test_queries_follow_the_clock(clock):
    q = Queue(clock=clock, lease_seconds=10, base_delay=5, max_attempts=2)
    job = q.submit("a")
    q.claim()
    seen = []
    for now in (9.9, 10, 14.9, 15):
        clock.now = now
        seen.append((q.state(job), q.stats()[q.state(job)]))
    assert seen == [("leased", 1), ("waiting", 1), ("waiting", 1), ("ready", 1)]
    q.claim()
    clock.now = 25
    assert q.stats() == {"ready": 0, "waiting": 0, "leased": 0, "done": 0, "dead": 1, "cancelled": 0}


def test_unknown_job(clock):
    q = Queue(clock=clock)
    with pytest.raises(UnknownJob):
        q.state(1)
    with pytest.raises(UnknownJob):
        q.cancel(1)
