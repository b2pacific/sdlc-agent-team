"""Flatten nested dicts and lists into a single-level dict."""

from typing import Any, Iterator, Tuple


def flatten(d: dict, sep: str = ".") -> dict:
    """Return a new flat dict whose keys are the paths in ``d`` joined by ``sep``.

    List elements use their index as the key segment. Empty dicts and lists
    are kept as leaves (as new objects); every other value is a leaf as is.
    The input is not mutated.

    Raises ValueError if ``sep`` is empty, if any dict key (after ``str()``)
    contains ``sep``, or if two paths produce the same flattened key
    (e.g. ``{1: 'x', '1': 'y'}``), rather than silently dropping a value.
    """
    if not sep:
        raise ValueError("sep must not be empty")

    result = {}
    for key, value in _children(d, sep):
        for path, leaf in _walk(key, value, sep):
            if path in result:
                raise ValueError(f"duplicate flattened key {path!r}")
            result[path] = leaf
    return result


def _walk(path: str, value: Any, sep: str) -> Iterator[Tuple[str, Any]]:
    """Yield (path, leaf) pairs for ``value`` located at ``path``."""
    if not isinstance(value, (dict, list)):
        yield path, value
    elif not value:
        yield path, {} if isinstance(value, dict) else []
    else:
        for key, child in _children(value, sep):
            yield from _walk(f"{path}{sep}{key}", child, sep)


def _children(container: Any, sep: str) -> Iterator[Tuple[str, Any]]:
    """Yield (segment, child) pairs, validating dict keys against ``sep``."""
    if isinstance(container, list):
        for index, child in enumerate(container):
            yield str(index), child
        return
    for key, child in container.items():
        segment = str(key)
        if sep in segment:
            raise ValueError(f"key {segment!r} contains separator {sep!r}")
        yield segment, child
