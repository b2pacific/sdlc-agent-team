import json
from dataclasses import FrozenInstanceError

import pytest

from bank import Bank
from bank.errors import (
    AccountFrozen,
    CurrencyMismatch,
    IdempotencyConflict,
    InsufficientFunds,
    InvalidAmount,
    InvalidTransfer,
    UnknownAccount,
    UnknownTransfer,
)
from bank.models import Transfer
from bank.replay import replay

FEES = "fees:EUR"


def make():
    b = Bank()
    b.open_account("alice", "EUR", overdraft=50)
    b.open_account("bob", "EUR")
    b.open_account("usd", "USD")
    b.deposit("alice", 1000)
    return b


def copies(b):
    """The bank itself, its replay and its JSON round trip."""
    result = [b, replay(b.journal()), Bank.from_dict(json.loads(json.dumps(b.to_dict())))]
    assert all(c.to_dict() == b.to_dict() for c in result)
    return result


def fails(b, error, call):
    before = b.to_dict()
    with pytest.raises(error):
        call(b)
    assert b.to_dict() == before
    copies(b)


def balances(b, *ids):
    return [b.balance(i) for i in ids]


def test_transfer_with_fee():
    b = make()
    t = b.transfer("alice", "bob", 100, fee_rate="0.015", key="k")
    assert t == Transfer("t1", "alice", "bob", 100, 2, "k", None)
    assert balances(b, "alice", "bob", FEES) == [898, 100, 2]
    assert b.account(FEES).currency == "EUR"
    with pytest.raises(FrozenInstanceError):
        t.amount = 1
    copies(b)


def test_fee_account_opened_only_for_non_zero_fee():
    b = make()
    b.transfer("alice", "bob", 1, fee_rate="0.5")  # rounds to 0
    with pytest.raises(UnknownAccount):
        b.account(FEES)


def test_source_covers_amount_and_fee_exactly():
    b = make()
    fails(b, InsufficientFunds, lambda b: b.transfer("alice", "bob", 1000, fee_rate="0.051"))
    b.transfer("alice", "bob", 1000, fee_rate="0.05")
    assert b.balance("alice") == -50


@pytest.mark.parametrize("error, args, kwargs", [
    (InvalidTransfer, ("alice", "alice", 1), {}),
    (InvalidTransfer, ("alice", "bob", 1), {"key": 1}),
    (UnknownAccount, ("alice", "nobody", 1), {}),
    (UnknownAccount, ("nobody", "bob", 1), {}),
    (CurrencyMismatch, ("alice", "usd", 1), {}),
    (InvalidAmount, ("alice", "bob", 0), {}),
    (InvalidAmount, ("alice", "bob", 1.0), {}),
    (InvalidAmount, ("alice", "bob", 1), {"fee_rate": 0.1}),
    (InvalidAmount, ("alice", "bob", 1), {"fee_rate": "-1"}),
    (InvalidAmount, ("alice", "bob", 1), {"fee_rate": "1e40"}),
    (InvalidAmount, ("alice", "bob", 100), {"fee_rate": "1e999999"}),
])
def test_failed_transfer_changes_nothing(error, args, kwargs):
    fails(make(), error, lambda b: b.transfer(*args, **kwargs))


@pytest.mark.parametrize("frozen", ["alice", "bob"])
def test_frozen_party(frozen):
    b = make()
    b.freeze(frozen)
    fails(b, AccountFrozen, lambda b: b.transfer("alice", "bob", 1))


def test_frozen_fee_account_only_blocks_fees():
    b = make()
    b.transfer("alice", "bob", 100, fee_rate="0.1")
    b.freeze(FEES)
    fails(b, AccountFrozen, lambda b: b.transfer("alice", "bob", 100, fee_rate="0.1"))
    fails(b, AccountFrozen, lambda b: b.reverse("t1"))
    b.transfer("alice", "bob", 100)
    b.reverse("t2")


def test_fee_account_opened_by_caller_in_other_currency():
    b = make()
    b.open_account(FEES, "USD")
    fails(b, CurrencyMismatch, lambda b: b.transfer("alice", "bob", 100, fee_rate="0.1"))


def test_repeated_key_returns_original_whatever_happened_since():
    b = make()
    t = b.transfer("alice", "bob", 100, fee_rate="0.1", key="")
    b.reverse(t.id)
    b.withdraw("alice", 1050)
    b.freeze("alice")
    b.freeze(FEES)
    for c in copies(b):
        before = c.to_dict()
        assert c.transfer("alice", "bob", 100, fee_rate="0.1", key="") == t
        assert c.to_dict() == before


@pytest.mark.parametrize("args, rate", [
    (("bob", "alice", 100), "0.1"),
    (("alice", "usd", 100), "0.1"),
    (("alice", "bob", 101), "0.1"),
    (("alice", "bob", 100), "0.101"),  # same fee, different rate
])
def test_key_conflict(args, rate):
    b = make()
    b.transfer("alice", "bob", 100, fee_rate="0.1", key="k")
    for c in copies(b):
        fails(c, IdempotencyConflict, lambda c: c.transfer(*args, fee_rate=rate, key="k"))


def test_failure_uses_up_neither_key_nor_id():
    b = make()
    fails(b, InsufficientFunds, lambda b: b.transfer("alice", "bob", 5000, key="k"))
    assert b.transfer("alice", "bob", 5, key="k").id == "t1"


def test_reverse():
    b = make()
    b.transfer("alice", "bob", 100, fee_rate="0.1", key="k")
    for c in copies(b):
        assert c.reverse("t1") == Transfer("t2", "bob", "alice", 100, 0, None, "t1")
        assert balances(c, "alice", "bob", FEES) == [1000, 0, 0]
        for d in copies(c):
            fails(d, InvalidTransfer, lambda d: d.reverse("t1"))
            fails(d, InvalidTransfer, lambda d: d.reverse("t2"))
            fails(d, UnknownTransfer, lambda d: d.reverse("t3"))
            assert d.transfer("alice", "bob", 1).id == "t3"


@pytest.mark.parametrize("payer", ["bob", FEES])
def test_reverse_needs_funds(payer):
    b = make()
    b.transfer("alice", "bob", 100, fee_rate="0.1")
    b.withdraw(payer, 1)
    fails(b, InsufficientFunds, lambda b: b.reverse("t1"))
    b.deposit(payer, 1)
    b.reverse("t1")


@pytest.mark.parametrize("frozen", ["alice", "bob"])
def test_reverse_frozen(frozen):
    b = make()
    b.transfer("alice", "bob", 100)
    b.freeze(frozen)
    fails(b, AccountFrozen, lambda b: b.reverse("t1"))


def test_fee_account_as_target():
    b = make()
    b.open_account(FEES, "EUR")
    b.transfer("alice", FEES, 100, fee_rate="0.1")
    assert balances(b, "alice", FEES) == [890, 110]
    b.withdraw(FEES, 5)  # covers the amount or the fee, but not both
    fails(b, InsufficientFunds, lambda b: b.reverse("t1"))
    b.deposit(FEES, 5)
    b.reverse("t1")
    assert balances(b, "alice", FEES) == [1000, 0]
    copies(b)


def test_fee_account_as_source():
    b = make()
    b.open_account(FEES, "EUR")
    b.deposit(FEES, 110)
    b.transfer(FEES, "bob", 100, fee_rate="0.1")
    assert balances(b, FEES, "bob") == [10, 100]
    b.withdraw(FEES, 10)  # the fee goes back to the account that pays it
    b.reverse("t1")
    assert balances(b, FEES, "bob") == [100, 0]
    copies(b)


def test_transfers_listing():
    b = make()
    b.open_account("carol", "EUR")
    t1 = b.transfer("alice", "bob", 100)
    t2 = b.transfer("alice", "carol", 10)
    t3 = b.reverse("t1")
    for c in copies(b):
        assert c.transfers() == [t1, t2, t3]
        assert c.transfers("bob") == [t1, t3]
        assert c.transfers("usd") == []
        with pytest.raises(UnknownAccount):
            c.transfers("nobody")
    b.transfers().clear()
    assert len(b.transfers()) == 3


def test_loads_version_1_data():
    data = make().to_dict()
    data = {"version": 1, "accounts": data["accounts"], "journal": data["journal"]}
    b = Bank.from_dict(json.loads(json.dumps(data)))
    assert b.transfers() == []
    assert b.transfer("alice", "bob", 100, fee_rate="0.1", key="k").id == "t1"
    copies(b)
