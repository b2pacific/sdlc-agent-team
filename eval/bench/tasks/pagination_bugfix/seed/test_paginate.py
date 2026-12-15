from paginate import paginate


def test_first_page():
    items, total = paginate(list(range(10)), 1, 5)
    assert items == [0, 1, 2, 3, 4]
