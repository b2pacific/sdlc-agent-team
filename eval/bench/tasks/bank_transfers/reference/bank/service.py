"""The public API."""
import copy
from dataclasses import asdict

from .errors import (
    AccountFrozen, CurrencyMismatch, DuplicateAccount, IdempotencyConflict, InsufficientFunds,
    InvalidAmount, InvalidTransfer, UnknownAccount, UnknownTransfer,
)
from .journal import Journal
from .models import Account, Transfer
from .money import apply_rate, check_amount

FORMAT_VERSION = 1


class Bank:
    def __init__(self):
        self._accounts = {}
        self._journal = Journal()
        self._transfers = {}    # id -> Transfer, in order
        self._fee_rates = {}    # id -> fee_rate as given (None for a reversal)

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

    # -- transfers ----------------------------------------------------------
    def transfer(self, source: str, target: str, amount: int, *, fee_rate: str = "0",
                 key: str | None = None) -> Transfer:
        if key is not None:
            for t in self._transfers.values():
                if t.key == key:
                    same = (type(amount) is int and
                            (t.source, t.target, t.amount, self._fee_rates[t.id])
                            == (source, target, amount, fee_rate))
                    if not same:
                        raise IdempotencyConflict(key)
                    return t
        check_amount(amount)
        fee = apply_rate(amount, fee_rate)
        if source == target:
            raise InvalidTransfer("source and target are the same account")
        src, dst = self._usable(source), self._usable(target)
        if src.currency != dst.currency:
            raise CurrencyMismatch(f"{src.currency} != {dst.currency}")
        t = Transfer(self._next_id(), source, target, amount, fee, key)
        fee_account = f"fees:{src.currency}"
        if fee and fee_account in self._accounts:
            self._usable(fee_account)
        # The source may itself be the fee account, which gets the fee back.
        self._check_funds(src, amount + (fee if source != fee_account else 0))
        if fee and fee_account not in self._accounts:
            self.open_account(fee_account, src.currency)
        self._apply(t, fee_account)
        self._remember(t, fee_rate)
        self._journal.append("transferred", transfer=asdict(t), fee_rate=fee_rate,
                             fee_account=fee_account)
        return t

    def reverse(self, transfer_id: str) -> Transfer:
        try:
            original = self._transfers[transfer_id]
        except KeyError:
            raise UnknownTransfer(transfer_id) from None
        if original.reverses is not None:
            raise InvalidTransfer(f"{transfer_id} is a reversal")
        if any(t.reverses == transfer_id for t in self._transfers.values()):
            raise InvalidTransfer(f"{transfer_id} is already reversed")
        payer, receiver = self._usable(original.target), self._usable(original.source)
        fee_account = f"fees:{payer.currency}"
        owed = {original.target: original.amount}
        if original.fee:
            self._usable(fee_account)
            owed[fee_account] = owed.get(fee_account, 0) + original.fee
        if receiver.id in owed:
            owed[receiver.id] -= original.amount + original.fee
        for account_id, total in owed.items():
            if total > 0:
                self._check_funds(self._accounts[account_id], total)
        t = Transfer(self._next_id(), original.target, original.source, original.amount, 0,
                     None, original.id)
        self._apply(t, fee_account, refund=original.fee)
        self._remember(t, None)
        self._journal.append("reversed", transfer=asdict(t), refund=original.fee,
                             fee_account=fee_account)
        return t

    def transfers(self, account_id: str | None = None) -> list:
        if account_id is None:
            return list(self._transfers.values())
        self._get(account_id)
        return [t for t in self._transfers.values() if account_id in (t.source, t.target)]

    def _next_id(self) -> str:
        return f"t{len(self._transfers) + 1}"

    def _apply(self, t: Transfer, fee_account: str, refund: int = 0) -> None:
        """Move the money; every check has already passed."""
        self._accounts[t.source].balance -= t.amount + t.fee
        self._accounts[t.target].balance += t.amount + refund
        if t.fee or refund:
            self._accounts[fee_account].balance += t.fee - refund

    def _remember(self, t: Transfer, fee_rate: str | None) -> None:
        self._transfers[t.id] = t
        self._fee_rates[t.id] = fee_rate

    # -- history and persistence --------------------------------------------
    def journal(self) -> list:
        return self._journal.events()

    def to_dict(self) -> dict:
        return {
            "version": FORMAT_VERSION,
            "accounts": [asdict(a) for a in self._accounts.values()],
            "transfers": [{**asdict(t), "fee_rate": self._fee_rates[t.id]}
                          for t in self._transfers.values()],
            "journal": self._journal.events(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Bank":
        bank = cls()
        bank._accounts = {a["id"]: Account(**a) for a in data["accounts"]}
        for saved in data.get("transfers", []):
            fields = dict(saved)
            fee_rate = fields.pop("fee_rate")
            bank._remember(Transfer(**fields), fee_rate)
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
