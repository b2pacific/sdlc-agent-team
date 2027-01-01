"""Task files, alerts and web pages."""
from __future__ import annotations

import json

import pytest

import orchestrator.orchestrator as orch
from tests.integration.conftest import db  # noqa: F401
from utils import tool_runner as tr
from utils.html_text import read_html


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

    def stop(_s):
        raise KeyboardInterrupt
    monkeypatch.setattr(orch.time, "sleep", stop)
    o.start()
    assert dispatched == [1]


def test_a_scheduled_file_is_refused_not_run_now(files, db, caplog):  # noqa: F811
    files(s={"task_id": "s", "description": "d", "schedule": {"cron": "0 9 * * *"}})
    assert db.get_task("s") is None and "no longer supported" in caplog.text


# ---------------------------------------------------------------- alerts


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
