"""Rebuild a Bank from its journal."""
from .journal import Journal
from .models import Account


def _opened(bank, e):
    bank._accounts[e["account"]] = Account(e["account"], e["currency"], 0, e["overdraft"])


def _deposited(bank, e):
    bank._accounts[e["account"]].balance += e["amount"]


def _withdrawn(bank, e):
    bank._accounts[e["account"]].balance -= e["amount"]


def _frozen(bank, e):
    bank._accounts[e["account"]].frozen = True


def _unfrozen(bank, e):
    bank._accounts[e["account"]].frozen = False


HANDLERS = {
    "opened": _opened,
    "deposited": _deposited,
    "withdrawn": _withdrawn,
    "frozen": _frozen,
    "unfrozen": _unfrozen,
}


def replay(events):
    from .service import Bank
    bank = Bank()
    for event in events:
        HANDLERS[event["kind"]](bank, event)
    bank._journal = Journal(events)
    return bank
