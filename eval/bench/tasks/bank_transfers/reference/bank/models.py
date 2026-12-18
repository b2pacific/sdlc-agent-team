from dataclasses import dataclass


@dataclass
class Account:
    id: str
    currency: str
    balance: int = 0
    overdraft: int = 0
    frozen: bool = False


@dataclass(frozen=True)
class Transfer:
    id: str
    source: str
    target: str
    amount: int
    fee: int
    key: str | None = None
    reverses: str | None = None
