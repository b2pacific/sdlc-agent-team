import math


def delay(attempt: int, base_delay: float, max_delay: float) -> float:
    """Seconds to wait after failed attempt number *attempt* (1 for the first)."""
    try:
        return min(math.ldexp(base_delay, attempt - 1), max_delay)
    except OverflowError:       # too big for a float, so certainly over the cap
        return max_delay
