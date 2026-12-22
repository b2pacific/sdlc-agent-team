"""Rebuild a Bank from its journal."""
from .journal import Journal
from .models import Account, Transfer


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


def _transferred(bank, e):
    t = Transfer(**e["transfer"])
    bank._apply(t, e["fee_account"])
    bank._remember(t, e["fee_rate"])


def _reversed(bank, e):
    t = Transfer(**e["transfer"])
    bank._apply(t, e["fee_account"], refund=e["refund"])
    bank._remember(t, None)


HANDLERS = {
    "opened": _opened,
    "deposited": _deposited,
    "withdrawn": _withdrawn,
    "frozen": _frozen,
    "unfrozen": _unfrozen,
    "transferred": _transferred,
    "reversed": _reversed,
}


def replay(events):
    from .service import Bank
    bank = Bank()
    for event in events:
        HANDLERS[event["kind"]](bank, event)
    bank._journal = Journal(events)
    return bank
