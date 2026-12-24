"""The heaps behind the queue: ready jobs, waiting jobs and running leases.

Entries are ordered by job id after the main key. Ids are unique and increase in
submission order, so ties are first-in first-out and jobs are never compared.
"""
import heapq


class ReadyHeap:
    """Highest priority first, then submission order."""

    def __init__(self):
        self._heap = []

    def push(self, job) -> None:
        heapq.heappush(self._heap, (-job.priority, job.id, job))

    def pop(self):
        return heapq.heappop(self._heap)[-1]

    def __len__(self) -> int:
        return len(self._heap)


class WaitingHeap:
    """Earliest ready_at first."""

    def __init__(self):
        self._heap = []

    def push(self, job) -> None:
        heapq.heappush(self._heap, (job.ready_at, job.id, job))

    def pop_due(self, now: float):
        """The next job whose wait has ended, or None."""
        if self._heap and self._heap[0][0] <= now:
            return heapq.heappop(self._heap)[-1]
        return None


class LeaseHeap:
    """Earliest expires_at first, with one entry per claim.

    Entries can be out of date: the lease may have ended or been extended since.
    """

    def __init__(self):
        self._heap = []

    def push(self, job) -> None:
        # The token is unique per claim, so jobs are never compared.
        heapq.heappush(self._heap, (job.expires_at, job.token, job))

    def pop_expired(self, now: float):
        """The next job whose current lease has expired, or None."""
        while self._heap and self._heap[0][0] <= now:
            _, token, job = heapq.heappop(self._heap)
            if job.token != token:
                continue        # that lease has already ended
            if job.expires_at > now:
                self.push(job)  # extended by a heartbeat
                continue
            return job
        return None
