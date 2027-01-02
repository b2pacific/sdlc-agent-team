from dataclasses import dataclass


@dataclass
class Account:
    id: str
    currency: str
    balance: int = 0
    overdraft: int = 0
    frozen: bool = False
