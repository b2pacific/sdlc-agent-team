import dataclasses
import json

import pytest

from bank import Bank, errors
from bank.replay import replay


def make(**overdraft):
    b = Bank()
    for name in ("alice", "bob", "carol"):
        b.open_account(name, "EUR", overdraft=overdraft.get(name, 0))
    b.open_account("dave", "USD")
    b.deposit("alice", 1000)
    return b


def saved(b):
    return Bank.from_dict(json.loads(json.dumps(b.to_dict())))


def replayed(b):
    return replay(json.loads(json.dumps(b.journal())))


def assert_unchanged(b, exc, call):
    before = json.dumps(b.to_dict(), sort_keys=True)
    with pytest.raises(exc):
        call()
    assert json.dumps(b.to_dict(), sort_keys=True) == before


def test_basic_transfer():
    b = make()
    t = b.transfer("alice", "bob", 300)
    assert (t.id, t.source, t.target, t.amount, t.fee, t.key, t.reverses) == (
        "t1", "alice", "bob", 300, 0, None, None)
    assert (b.balance("alice"), b.balance("bob")) == (700, 300)


def test_transfer_is_immutable():
    from bank.models import Transfer
    t = make().transfer("alice", "bob", 1)
    assert isinstance(t, Transfer)
    with pytest.raises(dataclasses.FrozenInstanceError):
        t.amount = 5


@pytest.mark.parametrize("amount,rate,fee", [(100, "0.025", 2), (300, "0.025", 8), (100, "0.015", 2),
                                             (500, "0.1", 50), (10, "0.05", 0)])
def test_fee_is_on_top_and_half_even(amount, rate, fee):
    b = make()
    assert b.transfer("alice", "bob", amount, fee_rate=rate).fee == fee
    assert b.balance("alice") == 1000 - amount - fee
    assert b.balance("bob") == amount
    if fee:
        assert b.balance("fees:EUR") == fee


def test_fee_account_only_opened_for_a_nonzero_fee():
    b = make()
    b.transfer("alice", "bob", 10, fee_rate="0.05")     # rounds to 0
    with pytest.raises(errors.UnknownAccount):
        b.balance("fees:EUR")


def test_failed_first_fee_does_not_open_the_fee_account():
    b = make()
    assert_unchanged(b, errors.InsufficientFunds,
                     lambda: b.transfer("alice", "bob", 1000, fee_rate="0.01"))
    with pytest.raises(errors.UnknownAccount):
        b.account("fees:EUR")


def test_overdraft_covers_amount_plus_fee():
    b = make(alice=10)
    b.transfer("alice", "bob", 1000, fee_rate="0.01")
    assert b.balance("alice") == -10
    b = make(alice=9)
    assert_unchanged(b, errors.InsufficientFunds,
                     lambda: b.transfer("alice", "bob", 1000, fee_rate="0.01"))


@pytest.mark.parametrize("args,exc", [
    (("alice", "dave", 1), errors.CurrencyMismatch),
    (("alice", "alice", 1), errors.InvalidTransfer),
    (("alice", "nobody", 1), errors.UnknownAccount),
    (("nobody", "alice", 1), errors.UnknownAccount),
    (("alice", "bob", 0), errors.InvalidAmount),
    (("alice", "bob", True), errors.InvalidAmount),
    (("alice", "bob", 1.0), errors.InvalidAmount),
])
def test_invalid_transfers_change_nothing(args, exc):
    b = make()
    assert issubclass(exc, errors.BankError)
    assert_unchanged(b, exc, lambda: b.transfer(*args))


@pytest.mark.parametrize("rate", ["-0.1", "abc", 0.1, "NaN"])
def test_bad_rate(rate):
    b = make()
    assert_unchanged(b, errors.InvalidAmount, lambda: b.transfer("alice", "bob", 10, fee_rate=rate))


@pytest.mark.parametrize("who", ["alice", "bob"])
def test_frozen_accounts(who):
    b = make()
    b.freeze(who)
    assert_unchanged(b, errors.AccountFrozen, lambda: b.transfer("alice", "bob", 10))


def test_frozen_fee_account_only_matters_with_a_fee():
    b = make()
    b.transfer("alice", "bob", 100, fee_rate="0.1")
    b.freeze("fees:EUR")
    assert_unchanged(b, errors.AccountFrozen,
                     lambda: b.transfer("alice", "bob", 100, fee_rate="0.1"))
    b.transfer("alice", "bob", 100)


def test_failed_calls_do_not_use_ids():
    b = make()
    with pytest.raises(errors.BankError):
        b.transfer("alice", "bob", 5000)
    assert b.transfer("alice", "bob", 1, key="k").id == "t1"
    b.transfer("alice", "bob", 1, key="k")
    assert b.transfer("alice", "bob", 1).id == "t2"


def test_repeat_returns_original_and_changes_nothing():
    b = make()
    t = b.transfer("alice", "bob", 900, fee_rate="0.01", key="k")
    b.freeze("alice")
    b.freeze("bob")
    before = b.to_dict()
    assert b.transfer("alice", "bob", 900, fee_rate="0.01", key="k") == t
    assert b.to_dict() == before


@pytest.mark.parametrize("args,rate", [
    (("alice", "bob", 11), "0.1"), (("alice", "carol", 10), "0.1"),
    (("carol", "bob", 10), "0.1"), (("alice", "bob", 10), "0.11"),
])
def test_key_conflict(args, rate):
    # 0.1 and 0.11 give the same fee on 10, but the argument still differs.
    b = make()
    b.transfer("alice", "bob", 10, fee_rate="0.1", key="k")
    assert_unchanged(b, errors.IdempotencyConflict, lambda: b.transfer(*args, fee_rate=rate, key="k"))


def test_failed_transfer_does_not_use_its_key():
    b = make()
    assert_unchanged(b, errors.InsufficientFunds, lambda: b.transfer("alice", "bob", 2000, key="k"))
    b.deposit("alice", 1000)
    assert b.transfer("alice", "bob", 500, key="k").amount == 500


def test_reverse_returns_amount_and_fee():
    b = make()
    t = b.transfer("alice", "bob", 100, fee_rate="0.1", key="k")
    r = b.reverse(t.id)
    assert (r.id, r.source, r.target, r.amount, r.fee, r.key, r.reverses) == (
        "t2", "bob", "alice", 100, 0, None, "t1")
    assert [b.balance(a) for a in ("alice", "bob", "fees:EUR")] == [1000, 0, 0]


def test_reverse_only_once_and_never_a_reversal():
    b = make()
    b.transfer("alice", "bob", 100)
    b.reverse("t1")
    assert_unchanged(b, errors.InvalidTransfer, lambda: b.reverse("t1"))
    assert_unchanged(b, errors.InvalidTransfer, lambda: b.reverse("t2"))
    assert_unchanged(b, errors.UnknownTransfer, lambda: b.reverse("t9"))


def test_reverse_needs_funds_in_target():
    b = make()
    b.transfer("alice", "bob", 100, fee_rate="0.1")
    b.withdraw("bob", 1)
    assert_unchanged(b, errors.InsufficientFunds, lambda: b.reverse("t1"))


def test_reverse_needs_funds_in_fee_account():
    b = make()
    b.transfer("alice", "bob", 100, fee_rate="0.1")
    b.withdraw("fees:EUR", 1)
    assert_unchanged(b, errors.InsufficientFunds, lambda: b.reverse("t1"))


@pytest.mark.parametrize("who", ["alice", "bob", "fees:EUR"])
def test_reverse_respects_freezes(who):
    b = make()
    b.transfer("alice", "bob", 100, fee_rate="0.1")
    b.freeze(who)
    assert_unchanged(b, errors.AccountFrozen, lambda: b.reverse("t1"))


def test_transfers_listing():
    b = make()
    b.transfer("alice", "bob", 100)
    b.transfer("alice", "carol", 100)
    b.reverse("t1")
    assert [t.id for t in b.transfers()] == ["t1", "t2", "t3"]
    assert [t.id for t in b.transfers("bob")] == ["t1", "t3"]
    assert b.transfers("dave") == []
    with pytest.raises(errors.UnknownAccount):
        b.transfers("nobody")
    b.transfers().clear()
    assert len(b.transfers()) == 3


@pytest.mark.parametrize("rebuild", [saved, replayed])
def test_rebuilt_bank_is_equivalent(rebuild):
    b = make()
    t1 = b.transfer("alice", "bob", 100, fee_rate="0.1", key="k")
    b.transfer("alice", "carol", 50)
    b.reverse("t2")
    c = rebuild(b)
    assert c.to_dict() == b.to_dict()
    assert c.transfers() == b.transfers()
    # ... and behaves the same from then on.
    assert c.transfer("alice", "bob", 100, fee_rate="0.1", key="k") == t1
    with pytest.raises(errors.IdempotencyConflict):
        c.transfer("alice", "bob", 100, fee_rate="0.2", key="k")
    with pytest.raises(errors.InvalidTransfer):
        c.reverse("t2")
    assert c.transfer("alice", "bob", 1).id == "t4"
    c.reverse("t1")
    assert c.balance("fees:EUR") == 0


def test_data_saved_by_the_old_version_still_loads():
    old = {"version": 1,
           "accounts": [{"id": "a", "currency": "EUR", "balance": 10, "overdraft": 0, "frozen": False},
                        {"id": "b", "currency": "EUR", "balance": 0, "overdraft": 0, "frozen": False}],
           "journal": [{"seq": 1, "kind": "opened", "account": "a", "currency": "EUR", "overdraft": 0},
                       {"seq": 2, "kind": "opened", "account": "b", "currency": "EUR", "overdraft": 0},
                       {"seq": 3, "kind": "deposited", "account": "a", "amount": 10}]}
    b = Bank.from_dict(old)
    assert b.transfers() == []
    assert b.transfer("a", "b", 10).id == "t1"
    assert replayed(b).to_dict() == b.to_dict()
