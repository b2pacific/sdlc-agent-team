def delay(attempt: int, base_delay: float, max_delay: float) -> float:
    """Seconds to wait after failed attempt number *attempt* (1 for the first)."""
    wait = base_delay
    for _ in range(attempt - 1):
        if wait >= max_delay:
            break               # also keeps huge attempt numbers from overflowing
        wait *= 2
    return min(wait, max_delay)
