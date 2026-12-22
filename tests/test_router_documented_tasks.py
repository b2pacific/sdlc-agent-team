"""Task examples from CLAUDE.md must get past the router's own requirements check.
The model's answers are the real ones that used to be rejected."""
import json

import pytest

import orchestrator.router as router


@pytest.mark.parametrize("description,pipeline,requires", [
    ("Give me my morning briefing", "briefing", ["gmail", "calendar", "internal_state_read"]),
    ("Add this to my knowledge base: https://docs.python.org/3/", "knowledge_ingest",
     ["external_read", "knowledge_rw"]),
    ("Ingest file:/Users/me/notes/project-ideas.md", "knowledge_ingest",
     ["workspace_read", "knowledge_rw"]),
])
def test_documented_tasks_route(monkeypatch, description, pipeline, requires):
    monkeypatch.setattr(router, "call_llm", lambda *a, **k: json.dumps(
        {"pipeline_type": pipeline, "requires": requires, "reasoning": ""}))
    assert router.route_task({"task_id": "t", "description": description}).pipeline_type == pipeline


@pytest.mark.parametrize("text,code", [
    ("fix flatten.py", True), ("add retries to app.tsx.", True), ("create main.go", True),
    ("add https://docs.python.org/3/ to my notes", False), ("add news.rss to my feeds", False),
    ("write to me on mail.google.com", False),
])
def test_only_real_code_files_count_as_code(text, code):
    assert bool(router._derive_required_resources(text)) is code
