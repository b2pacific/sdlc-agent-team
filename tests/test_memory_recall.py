"""Tests for utils.memory_recall — recall + format_recall_block."""
from __future__ import annotations

from utils import memory_recall
from utils.memory_recall import format_recall_block, _extract_keywords, TASK_KEY


class _FakeDB:
    """Minimal stand-in: records query args + access log calls."""

    def __init__(self, rows=None):
        self._rows = rows or []
        self.query_calls = []
        self.access_log = []

    def query_memories(self, keywords, limit=10, min_score=0.0, **kw):
        self.query_calls.append({"keywords": keywords, "limit": limit,
                                 "min_score": min_score})
        return self._rows[:limit]

    def log_memory_access(self, memory_id, task_id, agent_type):
        self.access_log.append((memory_id, task_id, agent_type))


def _rows(n):
    return [
        {"id": i, "content": f"learning {i}", "category": "build",
         "memory_type": "semantic"}
        for i in range(1, n + 1)
    ]


class TestKeywordExtraction:
    def test_drops_stopwords_and_short_tokens(self):
        task = {"description": "Create a Python script to parse fibonacci numbers"}
        kws = _extract_keywords(task)
        assert "python" in kws and "fibonacci" in kws and "parse" in kws
        # stopwords / boilerplate dropped
        assert "create" not in kws and "the" not in kws and "to" not in kws

    def test_dedupes_and_caps(self):
        task = {"description": "alpha alpha beta gamma delta epsilon zeta eta theta iota kappa"}
        kws = _extract_keywords(task)
        assert kws.count("alpha") == 1
        assert len(kws) <= 8

    def test_includes_spec_terms(self):
        task = {"description": "build it",
                "spec": {"acceptance_criteria": ["must validate checksum"]}}
        kws = _extract_keywords(task)
        assert "checksum" in kws or "validate" in kws


class TestRecall:
    def test_none_db_returns_empty(self):
        task = {"task_id": "t1", "description": "parse fibonacci"}
        assert memory_recall.recall(task, "pm", None) == []

    def test_returns_topk_and_logs_access(self):
        db = _FakeDB(_rows(10))
        task = {"task_id": "t1", "description": "parse fibonacci numbers"}
        out = memory_recall.recall(task, "coding", db, k=3)
        assert len(out) == 3
        assert db.query_calls[0]["limit"] == 3
        # access logged for each recalled memory, tagged with the agent
        assert db.access_log == [(1, "t1", "coding"), (2, "t1", "coding"),
                                 (3, "t1", "coding")]
        # stashed on the task dict for the prompt builder
        assert task[TASK_KEY] == out

    def test_no_keywords_short_circuits(self):
        db = _FakeDB(_rows(5))
        task = {"task_id": "t1", "description": "a the to of"}  # all stopwords
        out = memory_recall.recall(task, "pm", db)
        assert out == []
        assert db.query_calls == []  # never hit the DB

    def test_query_exception_is_swallowed(self):
        class Boom(_FakeDB):
            def query_memories(self, *a, **k):
                raise RuntimeError("db down")

        task = {"task_id": "t1", "description": "parse fibonacci"}
        out = memory_recall.recall(task, "pm", Boom())
        assert out == []
        assert task[TASK_KEY] == []

    def test_access_log_failure_does_not_break_recall(self):
        class BadLog(_FakeDB):
            def log_memory_access(self, *a, **k):
                raise RuntimeError("log table missing")

        db = BadLog(_rows(2))
        task = {"task_id": "t1", "description": "parse fibonacci"}
        out = memory_recall.recall(task, "pm", db)
        assert len(out) == 2  # recall still succeeds


class TestFormatBlock:
    def test_empty_when_no_memories(self):
        assert format_recall_block({}) == ""
        assert format_recall_block({TASK_KEY: []}) == ""
        assert format_recall_block("not a dict") == ""

    def test_renders_memories_with_category(self):
        task = {TASK_KEY: [
            {"content": "prefer pathlib over os.path", "category": "style"},
            {"content": "pin numpy < 2", "category": ""},
        ]}
        block = format_recall_block(task)
        assert "<relevant_past_learnings>" in block
        assert "</relevant_past_learnings>" in block
        assert "[style] prefer pathlib over os.path" in block
        assert "- pin numpy < 2" in block  # no prefix when category empty
