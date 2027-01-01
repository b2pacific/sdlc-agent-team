from __future__ import annotations

import itertools
import time
from typing import Any, Callable

from .backoff import delay
from .errors import LeaseLost, UnknownJob
from .heap import ReadyHeap, WaitingHeap
from .models import (
    CANCELLED, DEAD, DONE, FINISHED, LEASED, READY, STATES, WAITING, Job, Lease,
)


class Queue:
    def __init__(self, *, lease_seconds: float = 30, max_attempts: int = 3,
                 base_delay: float = 1, max_delay: float = 60,
                 clock: Callable[[], float] = time.monotonic):
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._clock = clock
        self._jobs: dict[int, Job] = {}
        self._by_key: dict[str, int] = {}
        self._ready = ReadyHeap()
        self._waiting = WaitingHeap()
        self._ids = itertools.count(1)
        self._tokens = itertools.count(1)

    # -- producers ----------------------------------------------------------
    def submit(self, payload: Any, *, priority: int = 0, dedup_key: str | None = None) -> int:
        if dedup_key is not None and dedup_key in self._by_key:
            return self._by_key[dedup_key]
        job = Job(next(self._ids), payload, priority, dedup_key)
        self._jobs[job.id] = job
        if dedup_key is not None:
            self._by_key[dedup_key] = job.id
        self._ready.push(job)
        return job.id

    def cancel(self, job_id: int) -> bool:
        job = self._get(job_id)
        if job.state in FINISHED:
            return False
        job.state = CANCELLED
        return True

    # -- workers ------------------------------------------------------------
    def claim(self) -> Lease | None:
        now = self._clock()
        self._requeue_expired(now)
        self._promote_waiting(now)
        while len(self._ready):
            job = self._ready.pop()
            if job.state != READY:
                continue        # cancelled while in the heap
            job.state = LEASED
            job.attempts += 1
            job.token = next(self._tokens)
            job.expires_at = now + self._lease_seconds
            return Lease(job.id, job.token, job.payload, job.attempts, job.expires_at)
        return None

    def heartbeat(self, lease: Lease) -> Lease:
        job = self._leased(lease)
        job.expires_at = self._clock() + self._lease_seconds
        return Lease(job.id, job.token, job.payload, job.attempts, job.expires_at)

    def complete(self, lease: Lease) -> None:
        job = self._leased(lease)
        job.state = DONE
        self._release_key(job)

    def fail(self, lease: Lease) -> None:
        job = self._leased(lease)
        if job.attempts >= self._max_attempts:
            job.state = DEAD
            return
        job.state = WAITING
        job.ready_at = self._clock() + delay(job.attempts - 1, self._base_delay, self._max_delay)
        self._waiting.push(job)

    # -- queries ------------------------------------------------------------
    def state(self, job_id: int) -> str:
        return self._get(job_id).state

    def stats(self) -> dict[str, int]:
        counts = dict.fromkeys(STATES, 0)
        for job in self._jobs.values():
            counts[job.state] += 1
        return counts

    # -- helpers ------------------------------------------------------------
    def _get(self, job_id: int) -> Job:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise UnknownJob(job_id) from None

    def _leased(self, lease: Lease) -> Job:
        job = self._get(lease.job_id)
        if job.state != LEASED:
            raise LeaseLost(lease.job_id)
        return job

    def _release_key(self, job: Job) -> None:
        if job.dedup_key is not None:
            self._by_key.pop(job.dedup_key, None)

    def _requeue_expired(self, now: float) -> None:
        for job in self._jobs.values():
            if job.state == LEASED and job.expires_at <= now:
                job.state = READY
                self._ready.push(job)

    def _promote_waiting(self, now: float) -> None:
        while (job := self._waiting.pop_due(now)) is not None:
            if job.state == WAITING:
                job.state = READY
                self._ready.push(job)
