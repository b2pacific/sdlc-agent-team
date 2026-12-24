import copy

import pytest

from flatten import flatten


@pytest.mark.parametrize(
    "data, expected",
    [
        ({}, {}),
        ({"a": 1}, {"a": 1}),
        ({"a": {"b": 1}}, {"a.b": 1}),
        ({"a": [10, {"b": 2}]}, {"a.0": 10, "a.1.b": 2}),
        ({"a": [[1, 2], [3]]}, {"a.0.0": 1, "a.0.1": 2, "a.1.0": 3}),
        ({"a": {}, "b": []}, {"a": {}, "b": []}),
        ({"a": {"b": {}, "c": [[], {}]}}, {"a.b": {}, "a.c.0": [], "a.c.1": {}}),
        ({1: {2: "x"}}, {"1.2": "x"}),
        ({None: {True: 1}}, {"None.True": 1}),
        (
            {"a": None, "b": {"c": False, "d": 0, "e": ""}},
            {"a": None, "b.c": False, "b.d": 0, "b.e": ""},
        ),
        ({"a": "text", "b": (1, 2)}, {"a": "text", "b": (1, 2)}),
        ({"": {"a": 1}}, {".a": 1}),
    ],
)
def test_flatten(data, expected):
    assert flatten(data) == expected


@pytest.mark.parametrize("sep", ["/", "__"])
def test_custom_separator(sep):
    assert flatten({"a": {"b.c": [1]}}, sep=sep) == {f"a{sep}b.c{sep}0": 1}


@pytest.mark.parametrize(
    "data",
    [
        {"a.b": 1},
        {"a": {"b.c": 1}},
        {"a": [{"b.c": 1}]},
        {"a.b": {}},
        {"a": {"b.c": []}},
        {1.5: "x"},
    ],
)
def test_key_containing_separator_raises(data):
    with pytest.raises(ValueError, match="contains separator"):
        flatten(data)


def test_separator_in_value_is_allowed():
    assert flatten({"a": "x.y"}) == {"a": "x.y"}


@pytest.mark.parametrize("data", [{}, {"a": 1}])
def test_empty_separator_raises(data):
    with pytest.raises(ValueError, match="must not be empty"):
        flatten(data, sep="")


@pytest.mark.parametrize("data", [{1: "x", "1": "y"}, {"a": {1: "x", "1": "y"}}])
def test_colliding_keys_raise(data):
    with pytest.raises(ValueError, match="duplicate"):
        flatten(data)


def test_input_not_mutated_or_aliased():
    data = {"a": {"b": [1, {"c": 2}]}, "d": {}, "e": []}
    original = copy.deepcopy(data)
    result = flatten(data)
    assert data == original
    result["d"]["new"] = 1
    result["e"].append(1)
    assert data == original
