class BankError(Exception):
    """Base class for every error raised by this package."""


class InvalidAmount(BankError):
    pass


class UnknownAccount(BankError):
    pass


class DuplicateAccount(BankError):
    pass


class AccountFrozen(BankError):
    pass


class InsufficientFunds(BankError):
    pass


class CurrencyMismatch(BankError):
    pass


class InvalidTransfer(BankError):
    pass


class IdempotencyConflict(BankError):
    pass


class UnknownTransfer(BankError):
    pass
