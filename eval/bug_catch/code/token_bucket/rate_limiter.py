"""Token bucket rate limiter."""

import math
import numbers
import time


class TokenBucket:
    """A token bucket that starts full and refills continuously.

    Not thread-safe: callers sharing a bucket between threads must lock it.
    """

    def __init__(self, capacity, refill_rate, clock=time.monotonic):
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
            raise ValueError("capacity must be an int > 0")
        if (
            not isinstance(refill_rate, numbers.Real)
            or not math.isfinite(refill_rate)
            or refill_rate < 0
        ):
            raise ValueError("refill_rate must be a finite number >= 0")
        self._capacity = capacity
        self._refill_rate = refill_rate
        self._clock = clock
        # Token count as of _updated_at. Both change only when tokens are
        # consumed, so frequent polling does not accumulate rounding error.
        self._tokens = float(capacity)
        self._updated_at = clock()

    def _tokens_at(self, now):
        # Never lose tokens if the clock steps backwards.
        elapsed = max(0.0, now - self._updated_at)
        return min(float(self._capacity), self._tokens + elapsed * self._refill_rate)

    def allow(self, tokens=1):
        """Consume `tokens` and return True if available, else return False."""
        if not tokens > 0:  # also rejects NaN
            raise ValueError("tokens must be > 0")
        now = self._clock()
        current = self._tokens_at(now)
        if current < tokens:
            return False
        self._tokens = current - tokens
        # Never move back, or time replayed by the clock would be credited twice.
        self._updated_at = max(self._updated_at, now)
        return True

    def available(self):
        """Return the current number of tokens."""
        return self._tokens_at(self._clock())
