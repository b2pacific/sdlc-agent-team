def delay(attempt: int, base_delay: float, max_delay: float) -> float:
    """Seconds to wait after failed attempt number *attempt* (1 for the first)."""
    if base_delay >= max_delay:
        return max_delay
    return base_delay * 2 ** (attempt - 1)
