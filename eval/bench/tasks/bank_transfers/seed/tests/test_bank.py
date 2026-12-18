import json

import pytest

from bank import Bank
from bank.errors import AccountFrozen, InsufficientFunds, InvalidAmount
from bank.money import apply_rate
from bank.replay import replay


def make():
    b = Bank()
    b.open_account("alice", "EUR", overdraft=50)
    b.deposit("alice", 100)
    return b


def test_withdraw_respects_overdraft():
    b = make()
    assert b.withdraw("alice", 150) == -50
    with pytest.raises(InsufficientFunds):
        b.withdraw("alice", 1)


def test_frozen():
    b = make()
    b.freeze("alice")
    with pytest.raises(AccountFrozen):
        b.deposit("alice", 1)


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "1"])
def test_bad_amounts(bad):
    with pytest.raises(InvalidAmount):
        make().deposit("alice", bad)


def test_apply_rate_half_even():
    assert [apply_rate(n, "0.5") for n in (1, 3, 5)] == [0, 2, 2]


def test_replay_and_round_trip():
    b = make()
    b.freeze("alice")
    assert replay(b.journal()).to_dict() == b.to_dict()
    assert Bank.from_dict(json.loads(json.dumps(b.to_dict()))).to_dict() == b.to_dict()
