import pytest
from lru_cache import LRUCache


def test_get_missing_returns_none_and_no_entry():
    c = LRUCache(2)
    assert c.get("x") is None
    assert len(c) == 0


def test_put_get():
    c = LRUCache(2)
    c.put("a", 1)
    assert c.get("a") == 1


def test_evicts_least_recently_used():
    c = LRUCache(2)
    c.put("a", 1); c.put("b", 2); c.put("c", 3)
    assert c.get("a") is None and c.get("b") == 2 and c.get("c") == 3


def test_get_refreshes_recency():
    c = LRUCache(2)
    c.put("a", 1); c.put("b", 2)
    c.get("a")
    c.put("c", 3)
    assert c.get("b") is None and c.get("a") == 1


def test_put_existing_overwrites_and_refreshes():
    c = LRUCache(2)
    c.put("a", 1); c.put("b", 2)
    c.put("a", 10)
    c.put("c", 3)
    assert c.get("a") == 10 and c.get("b") is None
    assert len(c) == 2


def test_capacity_one():
    c = LRUCache(1)
    c.put("a", 1); c.put("b", 2)
    assert c.get("a") is None and c.get("b") == 2 and len(c) == 1


def test_capacity_zero_stores_nothing():
    c = LRUCache(0)
    c.put("a", 1)
    assert c.get("a") is None and len(c) == 0


def test_negative_capacity_raises():
    with pytest.raises(ValueError):
        LRUCache(-1)
