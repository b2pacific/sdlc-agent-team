"""Task files, schedules, web pages, monitor intervals, alerts and note paths."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

import orchestrator.orchestrator as orch
from orchestrator.agent_registry import _parse_knowledge_task
from tests.integration.conftest import db  # noqa: F401
from utils import tool_runner as tr
from utils.cron import is_valid_cron, next_cron_time, to_utc
from utils.html_text import read_html


@pytest.fixture()
def local_tz(monkeypatch):
    def use(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()
    if not hasattr(time, "tzset"):
        pytest.skip("needs tzset")
    yield use
    monkeypatch.undo()
    time.tzset()


# ---------------------------------------------------------------- task files
@pytest.fixture()
def files(db, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(orch, "TASKS_DIR", str(tmp_path))
    o = orch.Orchestrator(db)

    def go(order=None, **contents):
        for name, data in contents.items():
            (tmp_path / f"{name}.json").write_text(json.dumps(data))
        if order:
            monkeypatch.setattr(orch.os, "listdir", lambda d: [f"{n}.json" for n in order])
        o._ingest_task_files()
        return o
    return go


def test_bad_files_dont_stop_good_ones_and_are_reported_once(files, db, caplog):  # noqa: F811
    bad = {"a": [1], "b": {"task_id": "x", "description": "d", "depends_on": "abc"},
           "c": {"task_id": "s", "description": "d", "schedule": "daily"},
           "d": {"task_id": "c", "description": "d", "schedule": {"type": "recurring", "cron": "x"}}}
    files(**bad, z={"task_id": "good", "description": "d"})
    assert db.get_task("good") and not db.get_task("x")
    before = len(caplog.records)
    assert before >= 4
    files()
    assert len(caplog.records) == before


def test_dependency_read_later_is_waited_for(files, db):  # noqa: F811
    files(order=["t2", "t1"], t2={"task_id": "t2", "description": "d", "depends_on": ["t1"]},
          t1={"task_id": "t1", "description": "d"})
    assert db.get_task("t1") and not db.get_task("t2")
    files()
    assert db.get_task("t2") and not db.deps_satisfied("t2")


def test_unknown_dependency_saves_nothing(db):  # noqa: F811
    with pytest.raises(ValueError, match="nope"):
        db.create_task("t", "d", depends_on=["nope"])
    assert not db.get_task("t")


def test_main_loop_survives_a_failing_step(db, monkeypatch):  # noqa: F811
    o, dispatched = orch.Orchestrator(db), []

    def boom():
        raise RuntimeError("disk full")
    boom.__name__ = "boom"
    monkeypatch.setattr(o, "_ingest_task_files", boom)
    monkeypatch.setattr(o, "_dispatch_ready_tasks", lambda: dispatched.append(1))
    monkeypatch.setattr(o, "_check_monitors", lambda: None)

    def stop(_s):
        raise KeyboardInterrupt
    monkeypatch.setattr(orch.time, "sleep", stop)
    o.start()
    assert dispatched == [1]


# ---------------------------------------------------------------- schedules
def _runs(expr, n=7):
    out, t = [], datetime(2026, 1, 1, tzinfo=timezone.utc)
    for _ in range(n):
        t = next_cron_time(expr, t)
        out.append(t.astimezone())
    return out


@pytest.mark.parametrize("expr,days", [
    ("0 9 * * 1-5", {"Mon", "Tue", "Wed", "Thu", "Fri"}), ("0 9 * * 0", {"Sun"}),
    ("0 9 * * 7", {"Sun"}), ("0 9 * * fri-sun", {"Fri", "Sat", "Sun"}), ("0 9 * * mon", {"Mon"})])
def test_cron_weekdays(expr, days):
    assert {t.strftime("%a") for t in _runs(expr)} == days


def test_cron_either_day_field_and_steps():
    assert all(t.day == 13 or t.strftime("%a") == "Fri" for t in _runs("0 0 13 * 5", 12))
    assert {t.minute for t in _runs("5/20 * * * *")} == {5, 25, 45}
    assert _runs("0 0 29 2 *", 1)[0].year == 2028


@pytest.mark.parametrize("bad", ["99 9 * * *", "*/0 * * * *", "0 9 * *", "0 9 31 2 *", "0 9 * * 5-1"])
def test_bad_cron_is_refused(bad):
    assert not is_valid_cron(bad)


def test_cron_is_local_time_also_across_dst(local_tz):
    local_tz("Asia/Kolkata")
    assert next_cron_time("0 9 * * *", datetime(2026, 1, 1, tzinfo=timezone.utc)).hour == 3
    local_tz("America/New_York")
    after = datetime(2026, 3, 7, 15, tzinfo=timezone.utc)
    assert [next_cron_time("0 9 * * *", after + timedelta(days=d)).hour for d in (0, 1)] == [13, 13]
    assert next_cron_time("0 9 * * *", after - timedelta(days=1)).hour == 14


def test_run_at_timezones(local_tz, db):  # noqa: F811
    local_tz("Asia/Kolkata")
    assert to_utc("2026-01-01T09:00:00") == "2026-01-01T03:30:00+00:00"
    assert to_utc("2026-01-01T09:00:00Z").startswith("2026-01-01T09:00")
    ago = datetime.now(timezone(timedelta(hours=9))) - timedelta(minutes=5)
    db.create_schedule("s", "d", "once", {}, run_at=ago.isoformat())
    assert [s["schedule_id"] for s in db.get_due_schedules()] == ["s"]
    with pytest.raises(ValueError):
        db.create_schedule("t", "d", "once", {}, run_at="tomorrow")


def test_schedule_file_keeps_settings_and_stays_deleted(files, db):  # noqa: F811
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    once = {"task_id": "s", "description": "d", "workspace_path": "/tmp/repo", "deliver": True,
            "schedule": {"run_at": past}}
    weekly = {"task_id": "w", "description": "d", "schedule": {"type": "recurring", "cron": "0 9 * * 1"}}
    o = files(s=once, w=weekly)
    o._check_schedules()
    task = db.get_task("sched_s_1")
    assert task["workspace_path"] == "/tmp/repo" and task["metadata_json"]["deliver"]
    db.delete_schedule("w")
    files()
    assert db.list_schedules() == []        # finished and deleted ones don't return
    db.create_schedule("w", "again", "recurring", {}, interval_seconds=60)
    assert len(db.list_schedules()) == 1


def test_recurring_schedule_with_a_task_id_runs_every_time(files, db):  # noqa: F811
    o = files()
    db.create_schedule("r", "d", "recurring", {"task_id": "daily"}, interval_seconds=60)
    for _ in range(2):
        db._execute("UPDATE scheduled_tasks SET next_run_at = '2020-01-01T00:00:00+00:00'")
        o._check_schedules()
    assert db.get_task("daily_1") and db.get_task("daily_2")


# ---------------------------------------------------------------- monitors
def test_monitor_interval_is_respected(db):  # noqa: F811
    for name, ago in (("early", 100), ("late", 130)):
        db.create_monitor(name, name, "url_change", {"url": "u"}, check_interval_seconds=7200)
        when = (datetime.now(timezone.utc) - timedelta(minutes=ago)).isoformat()
        db._execute("UPDATE monitors SET last_checked_at = ? WHERE id = ?", (when, name))
    assert [m["id"] for m in db.get_due_monitors()] == ["late"]


def test_ordinary_alerts_are_pushed(db, monkeypatch):  # noqa: F811
    import chat.server as server
    from utils.result_types import MonitorAlert
    pushed = []
    monkeypatch.setattr(server, "_push", pushed.append)
    orch.Orchestrator(db)._push_monitor_alerts([MonitorAlert(
        alert_id="a", monitor_name="m", content="c", severity="info", fired_at="")])
    assert pushed[0]["type"] == "monitor_alert"


# ---------------------------------------------------------------- web pages
PAGE = ("<!doctype html><html><head><title>T</title><style>.x{}</style></head><body>"
        "<nav><a href='/m'>Menu</a></nav><script>var a='<p>no</p>';</script><h1>Title &amp; more</h1>"
        "<p>First   <b>bold</b> text</p><p>See <a href='/doc'>the docs</a></p>" + "<p>word</p>" * 60
        + "<footer>Foot</footer></body></html>")


def test_html_becomes_text_with_links():
    text, links = read_html(PAGE, "https://x.org/a")
    assert "Title & more\n\nFirst bold text" in text
    assert not any(w in text for w in ("var a", "no</p>", ".x{", "Menu", "Foot"))
    assert links == [{"text": "the docs", "url": "https://x.org/doc"}]


def test_page_without_content_outside_its_menu_is_still_read():
    assert "Only text" in read_html("<html><body><nav>Only text</body></html>")[0]


class _Response:
    def __init__(self, body, ctype):
        from email.message import Message
        self._body, self.headers = body, Message()
        self.headers["Content-Type"] = ctype

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return self._body[:n]


@pytest.fixture()
def fetch(monkeypatch):
    def go(body, ctype, **args):
        monkeypatch.setattr(tr.urllib.request, "urlopen", lambda *a, **k: _Response(body, ctype))
        return tr.ToolRunner().execute("fetch_url", {"url": "https://x.org/a", **args})
    return go


def test_long_pages_come_in_parts(fetch):
    body = ("<html><body><p>" + "abcdefghi " * 5000 + "</p></body></html>").encode()
    first = fetch(body, "text/html")
    assert first["truncated"] and first["next_start"] == tr.PAGE_CHARS
    rest = fetch(body, "text/html", start=40_000)
    assert "truncated" not in rest and "links" not in rest
    assert len(fetch(body, "text/html", max_chars=0)["content"]) == 49_999


def test_other_content_is_left_alone(fetch):
    assert fetch(b'{"a": "<b>"}', "application/json")["content"] == '{"a": "<b>"}'
    assert fetch("é".encode("latin-1"), "text/plain; charset=latin-1")["content"] == "é"
    assert "not text" in fetch(b"%PDF", "application/pdf")["error"]


# ---------------------------------------------------------------- note paths
def test_note_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))    # "~" on Windows
    monkeypatch.setattr("config.KNOWLEDGE_DIR", str(tmp_path))
    note = tmp_path / "My Notes" / "ideas v2.md"
    note.parent.mkdir()
    note.write_text("x")

    def path(text):
        return _parse_knowledge_task({"description": text}, "ingest")["source_path"]
    for text in (f"Ingest file:{note}", f"Ingest file:{note}, please.", f'Ingest file:"{note}"',
                 "ingest file:~/My Notes/ideas v2.md", f"Remember this: {note}", f"ingest file://{note}",
                 f"ingest {note.as_uri().replace('%20', ' ')}"):
        assert path(text) == str(note), text
    assert path("ingest file:/no/such.md now") == "/no/such.md"
    assert path("Add https://x.org/Foo_(bar), thanks") == "https://x.org/Foo_(bar)"
    assert path("Add (https://x.org/a).") == "https://x.org/a"
    assert os.path.exists(path("Remember that A and/or B.c works"))      # a plain note
