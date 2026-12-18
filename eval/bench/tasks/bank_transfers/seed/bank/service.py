"""The public API."""
import copy
from dataclasses import asdict

from .errors import AccountFrozen, DuplicateAccount, InsufficientFunds, InvalidAmount, UnknownAccount
from .journal import Journal
from .models import Account
from .money import check_amount

FORMAT_VERSION = 1


class Bank:
    def __init__(self):
        self._accounts = {}
        self._journal = Journal()

    # -- accounts -----------------------------------------------------------
    def open_account(self, account_id: str, currency: str, overdraft: int = 0) -> Account:
        if account_id in self._accounts:
            raise DuplicateAccount(account_id)
        if isinstance(overdraft, bool) or not isinstance(overdraft, int) or overdraft < 0:
            raise InvalidAmount(f"overdraft must be an integer >= 0: {overdraft!r}")
        account = Account(account_id, currency, 0, overdraft)
        self._accounts[account_id] = account
        self._journal.append("opened", account=account_id, currency=currency, overdraft=overdraft)
        return copy.copy(account)

    def account(self, account_id: str) -> Account:
        return copy.copy(self._get(account_id))

    def balance(self, account_id: str) -> int:
        return self._get(account_id).balance

    def freeze(self, account_id: str) -> None:
        account = self._get(account_id)
        if not account.frozen:
            account.frozen = True
            self._journal.append("frozen", account=account_id)

    def unfreeze(self, account_id: str) -> None:
        account = self._get(account_id)
        if account.frozen:
            account.frozen = False
            self._journal.append("unfrozen", account=account_id)

    # -- money --------------------------------------------------------------
    def deposit(self, account_id: str, amount: int) -> int:
        check_amount(amount)
        account = self._usable(account_id)
        account.balance += amount
        self._journal.append("deposited", account=account_id, amount=amount)
        return account.balance

    def withdraw(self, account_id: str, amount: int) -> int:
        check_amount(amount)
        account = self._usable(account_id)
        self._check_funds(account, amount)
        account.balance -= amount
        self._journal.append("withdrawn", account=account_id, amount=amount)
        return account.balance

    # -- history and persistence --------------------------------------------
    def journal(self) -> list:
        return self._journal.events()

    def to_dict(self) -> dict:
        return {
            "version": FORMAT_VERSION,
            "accounts": [asdict(a) for a in self._accounts.values()],
            "journal": self._journal.events(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Bank":
        bank = cls()
        bank._accounts = {a["id"]: Account(**a) for a in data["accounts"]}
        bank._journal = Journal(data["journal"])
        return bank

    # -- helpers ------------------------------------------------------------
    def _get(self, account_id: str) -> Account:
        try:
            return self._accounts[account_id]
        except KeyError:
            raise UnknownAccount(account_id) from None

    def _usable(self, account_id: str) -> Account:
        account = self._get(account_id)
        if account.frozen:
            raise AccountFrozen(account_id)
        return account

    @staticmethod
    def _check_funds(account: Account, amount: int) -> None:
        if account.balance - amount < -account.overdraft:
            raise InsufficientFunds(account.id)
