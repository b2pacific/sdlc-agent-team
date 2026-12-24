from __future__ import annotations

import copy
import itertools
import time
from typing import Any, Callable

from .backoff import delay
from .errors import LeaseLost, UnknownJob
from .heap import LeaseHeap, ReadyHeap, WaitingHeap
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
        self._leases = LeaseHeap()
        self._ids = itertools.count(1)
        self._tokens = itertools.count(1)

    # -- producers ----------------------------------------------------------
    def submit(self, payload: Any, *, priority: int = 0, dedup_key: str | None = None) -> int:
        self._advance()
        if dedup_key is not None and dedup_key in self._by_key:
            return self._by_key[dedup_key]
        job = Job(next(self._ids), copy.deepcopy(payload), priority, dedup_key)
        self._jobs[job.id] = job
        if dedup_key is not None:
            self._by_key[dedup_key] = job.id
        self._ready.push(job)
        return job.id

    def cancel(self, job_id: int) -> bool:
        self._advance()
        job = self._get(job_id)
        if job.state in FINISHED:
            return False
        self._finish(job, CANCELLED)
        return True

    # -- workers ------------------------------------------------------------
    def claim(self) -> Lease | None:
        now = self._advance()
        while len(self._ready):
            job = self._ready.pop()
            if job.state != READY:
                continue        # cancelled while in the heap
            job.state = LEASED
            job.attempts += 1
            job.token = next(self._tokens)
            job.expires_at = now + self._lease_seconds
            self._leases.push(job)
            return self._lease(job)
        return None

    def heartbeat(self, lease: Lease) -> Lease:
        now = self._advance()
        job = self._leased(lease)
        job.expires_at = now + self._lease_seconds
        return self._lease(job)

    def complete(self, lease: Lease) -> None:
        self._advance()
        job = self._leased(lease)
        self._finish(job, DONE)

    def fail(self, lease: Lease) -> None:
        now = self._advance()
        self._attempt_failed(self._leased(lease), now)

    # -- queries ------------------------------------------------------------
    def state(self, job_id: int) -> str:
        self._advance()
        return self._get(job_id).state

    def stats(self) -> dict[str, int]:
        self._advance()
        counts = dict.fromkeys(STATES, 0)
        for job in self._jobs.values():
            counts[job.state] += 1
        return counts

    # -- helpers ------------------------------------------------------------
    def _advance(self) -> float:
        """Bring every job up to date with the clock and return the time used.

        Every public method calls this first, so none of them acts on a lease
        that has expired or a wait that has ended.
        """
        now = self._clock()
        # Expired leases first: their backoff may be over by now as well.
        while (job := self._leases.pop_expired(now)) is not None:
            self._attempt_failed(job, job.expires_at)
        while (job := self._waiting.pop_due(now)) is not None:
            if job.state == WAITING:    # otherwise cancelled while waiting
                job.state = READY
                self._ready.push(job)
        return now

    def _get(self, job_id: int) -> Job:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise UnknownJob(job_id) from None

    def _leased(self, lease: Lease) -> Job:
        job = self._get(lease.job_id)
        if job.state != LEASED or job.token != lease.token:
            raise LeaseLost(lease.job_id)
        return job

    def _lease(self, job: Job) -> Lease:
        """The job's current lease, with a payload the worker is free to change."""
        return Lease(job.id, job.token, copy.deepcopy(job.payload), job.attempts,
                     job.expires_at)

    def _attempt_failed(self, job: Job, failed_at: float) -> None:
        if job.attempts >= self._max_attempts:
            self._finish(job, DEAD)
            return
        job.state = WAITING
        job.token = None
        job.ready_at = failed_at + delay(job.attempts, self._base_delay, self._max_delay)
        self._waiting.push(job)

    def _finish(self, job: Job, state: str) -> None:
        job.state = state
        job.token = None
        if job.dedup_key is not None:
            self._by_key.pop(job.dedup_key, None)
