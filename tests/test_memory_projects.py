"""Lessons from one project don't turn up in another."""
from __future__ import annotations

from agents.memory.agent import MemoryAgent
from agents.reflection.agent import ReflectionAgent
from tests.test_checkout import env, git  # noqa: F401
from utils import memory_recall
from utils.memory_recall import project_of


def lessons(db, tid):
    return {m["content"] for m in memory_recall.recall(db.get_task(tid), "coding", db)}


def test_lessons_stay_with_their_project(env, monkeypatch):  # noqa: F811
    import agents.memory.agent as ma
    copy, other = env.tmp / "copy", env.tmp / "other"
    git(env.tmp, "clone", "-q", str(env.repo), str(copy))
    git(copy, "remote", "set-url", "origin", "https://github.com/Acme/Widgets.git")
    other.mkdir()
    git(other, "init", "-q")
    for tid, path in (("here", env.repo), ("copy", copy), ("other", other), ("none", None)):
        env.db.create_task(tid, "fix the parser", workspace_path=str(path) if path else None)
        monkeypatch.setattr(ma, "extract_learnings", lambda *a, tid=tid: {"memories": [
            {"memory_type": "semantic", "category": "c", "content": f"parser lesson from {tid}"}]})
        if tid != "copy":
            MemoryAgent(env.db).run("store", task=env.db.get_task(tid))
    env.db.store_memory("semantic", "c", "parser advice for everyone", [])
    general = "parser advice for everyone"
    assert lessons(env.db, "here") == lessons(env.db, "copy") == {"parser lesson from here", general}
    assert lessons(env.db, "other") == {"parser lesson from other", general}
    assert lessons(env.db, "none") == {"parser lesson from none", general}


def test_the_coding_agents_second_lookup_is_limited_too(env):  # noqa: F811
    env.db.store_memory("semantic", "c", "parser mine", [], relevance_score=0.9, repo="acme/widgets")
    env.db.store_memory("semantic", "c", "parser theirs", [], relevance_score=0.9, repo="x/y")
    found = MemoryAgent(env.db).run("query", keywords=["parser"], repo="acme/widgets").memories
    assert [m.content for m in found] == ["parser mine"]


def test_reflection_marks_whose_lesson_it_is(env, monkeypatch):  # noqa: F811
    import agents.reflection.agent as ra
    monkeypatch.setattr(ra, "analyze_outcomes", lambda **k: {
        "patterns_detected": ["pattern"], "failure_analysis": [{"task_id": "a", "root_cause": "r"}]})
    env.db.create_task("a", "x", workspace_path=str(env.repo))
    env.db.create_task("b", "y")
    reflect = ReflectionAgent(env.db, MemoryAgent(env.db))
    reflect.run(task_ids=["a"])
    reflect.run(task_ids=["a", "b"])
    rows = env.db._execute("SELECT category, repo FROM memories ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("pattern", "acme/widgets"), ("error", "acme/widgets"),
                                        ("pattern", None), ("error", "acme/widgets")]


def test_project_names(env):  # noqa: F811
    assert project_of({"task_id": "x"}) == ""
    assert project_of({"workspace_path": str(env.repo)}) == "acme/widgets"
    git(env.repo, "remote", "remove", "origin")
    (env.repo / "sub").mkdir()
    assert project_of({"workspace_path": str(env.repo / "sub")}) == str(env.repo.resolve())
