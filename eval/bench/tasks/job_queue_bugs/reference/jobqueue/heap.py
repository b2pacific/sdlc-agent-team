"""The two heaps behind the queue: jobs ready to run, and jobs waiting to be."""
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
