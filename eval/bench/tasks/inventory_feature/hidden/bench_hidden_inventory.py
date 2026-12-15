import pytest
from inventory import Item, Store


def _store():
    s = Store()
    s.add(Item("C3", "washer", 2, 0.05))
    s.add(Item("A1", "bolt", 10, 0.25))
    s.add(Item("B2", "nut", 3, 0.10))
    return s


def test_existing_behaviour_kept():
    s = _store()
    assert s.get("A1").name == "bolt"
    assert [i.sku for i in s.list()] == ["A1", "B2", "C3"]
    with pytest.raises(ValueError):
        s.add(Item("A1", "dup", 1, 1.0))


def test_remove_returns_item():
    s = _store()
    item = s.remove("B2")
    assert item.sku == "B2"
    assert [i.sku for i in s.list()] == ["A1", "C3"]


def test_remove_unknown_raises_keyerror():
    with pytest.raises(KeyError):
        _store().remove("ZZ")


def test_low_stock_strict_and_sorted():
    s = _store()
    assert [i.sku for i in s.low_stock(3)] == ["C3"]
    assert [i.sku for i in s.low_stock(4)] == ["B2", "C3"]
    assert s.low_stock(0) == []


def test_total_value():
    assert _store().total_value() == pytest.approx(2.9)
    assert Store().total_value() == 0.0


def test_total_value_rounded():
    s = Store()
    s.add(Item("X", "x", 3, 0.3333))
    assert s.total_value() == 1.0
