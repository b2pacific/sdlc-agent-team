"""The public API."""
import copy
from dataclasses import asdict

from .errors import (
    AccountFrozen,
    CurrencyMismatch,
    DuplicateAccount,
    IdempotencyConflict,
    InsufficientFunds,
    InvalidAmount,
    InvalidTransfer,
    UnknownAccount,
    UnknownTransfer,
)
from .journal import Journal
from .models import Account, Transfer
from .money import apply_rate, check_amount

FORMAT_VERSION = 2  # 2 added transfers and fee_rates


class Bank:
    def __init__(self):
        self._accounts = {}
        self._journal = Journal()
        self._transfers = {}  # transfer id -> Transfer, oldest first
        self._reversed = set()  # ids of transfers that have been reversed
        self._keys = {}  # idempotency key -> transfer id
        self._fee_rates = {}  # idempotency key -> fee_rate it was used with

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
    def transfer(self, source: str, target: str, amount: int, *, fee_rate: str = "0", key: str = None) -> Transfer:
        """Move *amount* from source to target, charging the source a fee on top.

        Repeating a successful call with the same *key* returns its Transfer.
        """
        if key is not None and not isinstance(key, str):
            raise InvalidTransfer(f"key must be a string: {key!r}")
        # Before any account check: a repeat succeeds whatever happened since.
        if key in self._keys:
            original = self._transfers[self._keys[key]]
            used = (original.source, original.target, original.amount, self._fee_rates[key])
            if (source, target, amount, fee_rate) != used:
                raise IdempotencyConflict(key)
            check_amount(amount)  # 100.0 and True equal ints but aren't valid
            return original

        check_amount(amount)
        fee = apply_rate(amount, fee_rate)
        if source == target:
            raise InvalidTransfer("source and target are the same account")
        payer = self._usable(source)
        payee = self._usable(target)
        if payer.currency != payee.currency:
            raise CurrencyMismatch(f"{payer.currency} != {payee.currency}")
        fee_id = self._fee_account_id(payer.currency)
        if fee and fee_id in self._accounts:
            # A caller may have opened this id themselves, in any currency.
            if self._usable(fee_id).currency != payer.currency:
                raise CurrencyMismatch(f"{fee_id} is not a {payer.currency} account")
        self._check_funds(payer, amount + fee)

        # Nothing below can fail.
        if fee and fee_id not in self._accounts:
            self.open_account(fee_id, payer.currency)
        transfer = Transfer(self._next_transfer_id(), source, target, amount, fee, key)
        self._apply_transfer(transfer, fee_rate)
        self._journal.append(
            "transferred", id=transfer.id, source=source, target=target,
            amount=amount, fee=fee, fee_rate=fee_rate, key=key,
        )
        return transfer

    def reverse(self, transfer_id: str) -> Transfer:
        """Undo a transfer completely, including its fee."""
        try:
            original = self._transfers[transfer_id]
        except KeyError:
            raise UnknownTransfer(transfer_id) from None
        if original.reverses is not None:
            raise InvalidTransfer(f"{transfer_id} is a reversal")
        if transfer_id in self._reversed:
            raise InvalidTransfer(f"{transfer_id} is already reversed")
        # Check net changes: the fee account may itself be the source or target.
        for account_id, change in self._reversal_changes(original).items():
            account = self._usable(account_id)
            if change < 0:
                self._check_funds(account, -change)

        reversal = Transfer(
            self._next_transfer_id(), original.target, original.source, original.amount, reverses=original.id
        )
        self._apply_reversal(reversal)
        self._journal.append(
            "reversed", id=reversal.id, source=reversal.source, target=reversal.target,
            amount=reversal.amount, reverses=original.id,
        )
        return reversal

    def transfers(self, account_id: str = None) -> list:
        """Transfers and reversals, oldest first, optionally for one account."""
        if account_id is None:
            return list(self._transfers.values())
        self._get(account_id)
        return [t for t in self._transfers.values() if account_id in (t.source, t.target)]

    # -- history and persistence --------------------------------------------
    def journal(self) -> list:
        return self._journal.events()

    def to_dict(self) -> dict:
        return {
            "version": FORMAT_VERSION,
            "accounts": [asdict(a) for a in self._accounts.values()],
            "journal": self._journal.events(),
            "transfers": [asdict(t) for t in self._transfers.values()],
            "fee_rates": dict(self._fee_rates),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Bank":
        bank = cls()
        bank._accounts = {a["id"]: Account(**a) for a in data["accounts"]}
        bank._journal = Journal(data["journal"])
        # Version 1 data has no transfers.
        for item in data.get("transfers", ()):
            bank._record(Transfer(**item))
        bank._fee_rates = dict(data.get("fee_rates", {}))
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
    def _fee_account_id(currency: str) -> str:
        return f"fees:{currency}"

    def _next_transfer_id(self) -> str:
        return f"t{len(self._transfers) + 1}"

    def _reversal_changes(self, original: Transfer) -> dict:
        """Net balance change per account when *original* is reversed."""
        changes = {original.target: -original.amount, original.source: original.amount + original.fee}
        if original.fee:
            fee_id = self._fee_account_id(self._accounts[original.source].currency)
            changes[fee_id] = changes.get(fee_id, 0) - original.fee
        return changes

    # The _apply methods change state without checks or journalling; replay
    # uses them too.
    def _apply_transfer(self, transfer: Transfer, fee_rate: str) -> None:
        source = self._accounts[transfer.source]
        source.balance -= transfer.amount + transfer.fee
        self._accounts[transfer.target].balance += transfer.amount
        if transfer.fee:
            self._accounts[self._fee_account_id(source.currency)].balance += transfer.fee
        self._record(transfer)
        if transfer.key is not None:
            self._fee_rates[transfer.key] = fee_rate

    def _apply_reversal(self, reversal: Transfer) -> None:
        for account_id, change in self._reversal_changes(self._transfers[reversal.reverses]).items():
            self._accounts[account_id].balance += change
        self._record(reversal)

    def _record(self, transfer: Transfer) -> None:
        self._transfers[transfer.id] = transfer
        if transfer.key is not None:
            self._keys[transfer.key] = transfer.id
        if transfer.reverses is not None:
            self._reversed.add(transfer.reverses)

    @staticmethod
    def _check_funds(account: Account, amount: int) -> None:
        if account.balance - amount < -account.overdraft:
            raise InsufficientFunds(account.id)
