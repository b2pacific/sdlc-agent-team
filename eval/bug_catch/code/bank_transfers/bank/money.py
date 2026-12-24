"""Money helpers. Amounts are ints in minor units; rates are decimal strings."""
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, InvalidOperation

from .errors import InvalidAmount


def check_amount(amount) -> int:
    """Return *amount* if it is a positive int, else raise InvalidAmount."""
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise InvalidAmount(f"amount must be a positive integer: {amount!r}")
    return amount


def apply_rate(amount: int, rate: str) -> int:
    """amount * rate, rounded half to even. *rate* is a decimal string >= 0."""
    if not isinstance(rate, str):
        raise InvalidAmount(f"rate must be a decimal string: {rate!r}")
    try:
        value = Decimal(rate)
    except InvalidOperation:
        raise InvalidAmount(f"rate must be a decimal string: {rate!r}") from None
    if not value.is_finite() or value < 0:
        raise InvalidAmount(f"rate must be finite and >= 0: {rate!r}")
    try:
        return int((Decimal(amount) * value).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
    except DecimalException:
        raise InvalidAmount(f"amount * rate is too large: {amount!r} * {rate!r}") from None
