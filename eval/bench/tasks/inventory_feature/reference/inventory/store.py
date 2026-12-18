from __future__ import annotations

from .models import Item


class Store:
    """In-memory inventory keyed by SKU."""

    def __init__(self):
        self._items: dict[str, Item] = {}

    def add(self, item: Item) -> None:
        if item.sku in self._items:
            raise ValueError(f"duplicate sku: {item.sku}")
        self._items[item.sku] = item

    def get(self, sku: str) -> Item:
        return self._items[sku]

    def list(self) -> list[Item]:
        return sorted(self._items.values(), key=lambda i: i.sku)

    def remove(self, sku: str) -> Item:
        return self._items.pop(sku)

    def low_stock(self, threshold: int) -> list[Item]:
        return [i for i in self.list() if i.quantity < threshold]

    def total_value(self) -> float:
        return round(sum(i.quantity * i.price for i in self._items.values()), 2)
