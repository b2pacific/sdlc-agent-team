import pytest

from inventory import Item, Store


def test_add_and_get():
    s = Store()
    s.add(Item("A1", "bolt", 5, 0.25))
    assert s.get("A1").name == "bolt"


def test_duplicate_sku_rejected():
    s = Store()
    s.add(Item("A1", "bolt", 5, 0.25))
    with pytest.raises(ValueError):
        s.add(Item("A1", "nut", 1, 0.1))


def test_list_sorted_by_sku():
    s = Store()
    s.add(Item("B2", "nut", 1, 0.1))
    s.add(Item("A1", "bolt", 5, 0.25))
    assert [i.sku for i in s.list()] == ["A1", "B2"]
