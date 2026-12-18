"""Pagination helper."""


def paginate(items, page, per_page):
    """Return (page_items, total_pages) for a 1-indexed page."""
    total_pages = len(items) // per_page
    start = page * per_page
    return items[start:start + per_page], total_pages
