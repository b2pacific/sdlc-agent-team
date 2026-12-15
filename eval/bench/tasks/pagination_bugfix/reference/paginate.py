"""Pagination helper."""
import math


def paginate(items, page, per_page):
    """Return (page_items, total_pages) for a 1-indexed page."""
    if per_page <= 0 or page <= 0:
        raise ValueError("page and per_page must be positive")
    total_pages = math.ceil(len(items) / per_page)
    if page > total_pages:
        return [], total_pages
    start = (page - 1) * per_page
    return items[start:start + per_page], total_pages
