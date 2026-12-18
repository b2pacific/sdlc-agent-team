import copy

import pytest
from flatten import flatten


def test_nested_dicts():
    assert flatten({"a": {"b": 1, "c": {"d": 2}}, "e": 3}) == {"a.b": 1, "a.c.d": 2, "e": 3}


def test_lists_use_index():
    assert flatten({"a": [10, {"b": 2}]}) == {"a.0": 10, "a.1.b": 2}


def test_nested_lists():
    assert flatten({"m": [[1, 2], [3]]}) == {"m.0.0": 1, "m.0.1": 2, "m.1.0": 3}


def test_empty_containers_are_leaves():
    assert flatten({"a": {}, "b": [], "c": {"d": {}}}) == {"a": {}, "b": [], "c.d": {}}


def test_non_string_keys():
    assert flatten({1: {2: "x"}}) == {"1.2": "x"}


def test_custom_separator():
    assert flatten({"a": {"b": [1]}}, sep="/") == {"a/b/0": 1}


def test_key_containing_separator_raises():
    with pytest.raises(ValueError):
        flatten({"a.b": 1})
    with pytest.raises(ValueError):
        flatten({"x": {"y/z": 1}}, sep="/")


def test_empty_top_level():
    assert flatten({}) == {}


def test_none_and_scalars_are_leaves():
    assert flatten({"a": None, "b": False, "c": 0, "d": ""}) == {"a": None, "b": False, "c": 0, "d": ""}


def test_input_not_mutated():
    d = {"a": {"b": [1, {"c": 2}]}, "e": {}}
    snapshot = copy.deepcopy(d)
    flatten(d)
    assert d == snapshot
