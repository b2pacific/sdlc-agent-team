import copy


class Journal:
    """Append-only list of events. An event is a JSON-serialisable dict."""

    def __init__(self, events=()):
        self._events = [copy.deepcopy(e) for e in events]

    def append(self, kind: str, **data) -> None:
        self._events.append({"seq": len(self._events) + 1, "kind": kind, **copy.deepcopy(data)})

    def events(self) -> list:
        return copy.deepcopy(self._events)
