import pytest
from paginate import paginate


def test_first_page():
    assert paginate(list(range(10)), 1, 5) == ([0, 1, 2, 3, 4], 2)


def test_second_page():
    assert paginate(list(range(10)), 2, 5) == ([5, 6, 7, 8, 9], 2)


def test_partial_last_page():
    assert paginate(list(range(7)), 3, 3) == ([6], 3)


def test_total_pages_rounds_up():
    assert paginate(list(range(11)), 1, 5)[1] == 3


def test_page_beyond_range():
    assert paginate(list(range(4)), 3, 2) == ([], 2)


def test_empty_list():
    assert paginate([], 1, 5) == ([], 0)


@pytest.mark.parametrize("page,per_page", [(0, 5), (-1, 5), (1, 0), (1, -3)])
def test_invalid_args(page, per_page):
    with pytest.raises(ValueError):
        paginate([1, 2, 3], page, per_page)
