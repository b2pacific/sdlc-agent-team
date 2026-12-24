from dataclasses import dataclass
from typing import Optional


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
    fee: int = 0
    key: Optional[str] = None
    reverses: Optional[str] = None
