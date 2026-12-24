"""Regression tests for the second repo audit (research cache, memory wipe,
chat page HTML, learning on unfinished runs, reload status list, stale
approvals)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from db.schema import initialize_db
from db.manager import DatabaseManager
from utils import task_inbox

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "t.db")
    initialize_db(path)
    return DatabaseManager(path)


def test_research_cache_hit_on_second_lookup(db):
    db.save_research("stone age tools", ["a"], ["b"], "research", "t1")
    hit = db.find_research("stone age tools", max_age=3600)
    assert hit and hit["insights"] == ["a"]


def test_research_cache_old_rows_without_time_zone_expire(db):
    db.save_research("q", [], [], "research", "t1")
    db._execute("UPDATE research SET cached_at = '2000-01-01 00:00:00'")
    assert db.find_research("q", max_age=3600) is None
    assert db.find_research("q") is not None  # no max_age: never expires


def test_storing_memories_never_deletes_earlier_ones(db):
    from agents.memory.agent import MemoryAgent
    for i in range(60):
        db.store_memory(memory_type="semantic", category="c", content=f"lesson {i}",
                        tags=[], source_task_id="old")
    new = {"memories": [{"memory_type": "semantic", "category": "c", "content": "new"}]}
    with mock.patch("agents.memory.agent.extract_learnings", return_value=new):
        MemoryAgent(db).run(action="store", task={"task_id": "t"}, pipeline_result={},
                            stage_outputs={})
    assert db.get_memory_count() == 61


@pytest.mark.parametrize("status,learns", [
    ("pending", False), ("needs_input", False), ("completed", True), ("failed", True),
])
def test_learning_only_after_the_run_is_over(db, status, learns):
    from orchestrator.orchestrator import Orchestrator
    db.create_task(task_id="t", description="x")
    db.update_task_status("t", status)
    memory = mock.Mock()
    fake = SimpleNamespace(db=db, _memory=memory, _reflection=mock.Mock(),
                           _reflection_lock=__import__("threading").Lock(),
                           _tasks_since_reflection=0, _reflections_since_audit=0)
    fake._charged_to = lambda *a: Orchestrator._charged_to(fake, *a)
    Orchestrator._post_pipeline(fake, "t")
    assert memory.run.called is learns


def test_reload_resends_notes_for_every_running_stage(db):
    from chat.server import _pending_inbox_by_task
    for tid, status in (("c", "coding"), ("v", "verifying"), ("n", "needs_input"),
                        ("d", "completed")):
        db.create_task(task_id=tid, description="x")
        db.update_task_status(tid, status)
        task_inbox.post_note(tid, f"note for {tid}", source="user", db=db)
    assert set(_pending_inbox_by_task(db)) == {"c", "v", "n"}


def test_startup_expires_approvals_nobody_waits_for(db):
    db.create_task(task_id="t", description="x")
    cmd = db.create_approval(task_id="t", agent="coding", action_type="command",
                             description="rm", payload={"command": "rm x"})
    clar = db.create_approval(task_id="t", agent="coding", action_type="clarification",
                              description="which?", payload={})
    assert db.expire_stale_approvals() == 1
    assert db.get_pending_approvals() == []
    assert [c["id"] for c in db.get_pending_clarifications()] == [clar]
    assert db.get_approval(cmd)["status"] == "expired"


# ------------------------------------------------------------------ chat page

def _page() -> str:
    with open(os.path.join(ROOT, "chat", "static", "index.html"), encoding="utf-8") as f:
        return f.read()


def test_chat_page_loads_no_outside_scripts():
    assert not re.search(r"<script[^>]+src=[\"']?https?:", _page())


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_chat_replies_cannot_inject_html():
    script = r"""
const src = require('fs').readFileSync(process.argv[1], 'utf8');
const pick = n => { const a = src.indexOf('function ' + n + '(');
  let d = 0, i = src.indexOf('{', a);
  for (;; i++) { if (src[i] == '{') d++; if (src[i] == '}' && --d == 0) break; }
  return src.slice(a, i + 1); };
eval(pick('esc') + pick('mdInline') + pick('renderMd') + ';globalThis.r = renderMd');
process.stdout.write(JSON.stringify(JSON.parse(process.argv[2]).map(r)));
"""
    cases = ['<img src=x onerror=alert(1)>', '[x](javascript:alert(1))',
             '**b** `<i>` [ok](https://example.com)']
    out = subprocess.run(
        ["node", "-e", script, os.path.join(ROOT, "chat", "static", "index.html"),
         json.dumps(cases)], capture_output=True, text=True, check=True).stdout
    html = json.loads(out)
    assert "<img" not in html[0] and "&lt;img" in html[0]
    assert "href" not in html[1]
    assert "<strong>b</strong>" in html[2] and "<code>&lt;i&gt;</code>" in html[2]
    assert 'href="https://example.com"' in html[2]
