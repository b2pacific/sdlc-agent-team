"""Which names in a task count as code files."""
import pytest

import orchestrator.router as router


@pytest.mark.parametrize("text,code", [
    ("fix flatten.py", True), ("add retries to app.tsx.", True), ("create main.go", True),
    ("add https://docs.python.org/3/ to my notes", False), ("add news.rss to my feeds", False),
    ("write to me on mail.google.com", False),
])
def test_only_real_code_files_count_as_code(text, code):
    assert bool(router._derive_required_resources(text)) is code
