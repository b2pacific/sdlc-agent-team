"""Session hub: permissions, lifecycle, transcripts and access control.

Claude Code itself is replaced by a fake client here.
"""
import asyncio
import json
import os
import subprocess
import sys
import uuid

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ResultMessage, ToolPermissionContext
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hub.auth import hub_secret
from hub import transcripts
from hub.central import Central
from hub.manager import HubError, SessionManager
from hub.server import Board, create_app
from hub.terminals import CloseError, close_terminal_session

SUGGESTION = {"type": "addRules", "behavior": "allow", "destination": "localSettings",
              "rules": [{"toolName": "Bash", "ruleContent": "ls:*"}]}


class FakeClient:
    """Asks for permission when told ``ask <tool>``; otherwise just finishes."""
    made = []
    fail = False

    def __init__(self, options):
        self.options, self.inbox, self.results = options, asyncio.Queue(), []
        FakeClient.made.append(self)

    async def __aenter__(self):
        if FakeClient.fail:
            raise RuntimeError("no login")
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, text):
        await self.inbox.put(text)

    async def set_permission_mode(self, mode):
        self.mode = mode

    async def receive_messages(self):
        while True:
            text = await self.inbox.get()
            if text.startswith("ask "):
                tool = text[4:]
                tool_input = {"questions": [{"question": "Tea?", "options": []}]} if tool == "AskUserQuestion" else {"command": "ls"}
                self.results.append(await self.options.can_use_tool(
                    tool, tool_input, ToolPermissionContext(suggestions=[SUGGESTION, {"type": "setMode", "mode": "acceptEdits"}])))
            yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s")


@pytest.fixture(autouse=True)
def _fresh_fake():
    FakeClient.made, FakeClient.fail = [], False


def run(tmp_path, scenario, open_elsewhere=False):
    async def main():
        async def elsewhere(_id):
            return open_elsewhere
        manager = SessionManager(tmp_path / "s.json", lambda: None, elsewhere, client_factory=FakeClient)
        try:
            await scenario(manager)
        finally:
            await manager.shutdown()
    asyncio.run(main())


async def until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("decision, allowed", [("allow", True), ("deny", False)])
def test_permission_waits_for_the_user(tmp_path, decision, allowed):
    async def scenario(m):
        s = await m.create(str(tmp_path), "ask Bash")
        await until(lambda: s.pending)
        await asyncio.sleep(0.05)
        assert s.public()["status"] == "needs_you" and not FakeClient.made[0].results
        request = s.public()["pending"][0]
        json.dumps(request)  # goes to the page as is
        m.answer(s.id, request["id"], decision)
        await until(lambda: s.status == "idle")
        assert isinstance(FakeClient.made[0].results[0], PermissionResultAllow if allowed else PermissionResultDeny)
        assert not s.pending
        with pytest.raises(HubError):
            m.answer(s.id, request["id"], "allow")
    run(tmp_path, scenario)


def test_allow_for_session_never_touches_saved_settings(tmp_path):
    async def scenario(m):
        s = await m.create(str(tmp_path), "ask Bash")
        await until(lambda: s.pending)
        request = s.public()["pending"][0]
        assert request["session_rules"] == ["Bash(ls:*)"]
        m.answer(s.id, request["id"], "allow_session")
        await until(lambda: FakeClient.made[0].results)
        updates = FakeClient.made[0].results[0].updated_permissions
        assert [(u.type, u.destination) for u in updates] == [("addRules", "session")]
    run(tmp_path, scenario)


def test_question_needs_an_answer(tmp_path):
    async def scenario(m):
        s = await m.create(str(tmp_path), "ask AskUserQuestion")
        await until(lambda: s.pending)
        rid = next(iter(s.pending))
        for bad in (None, {}, {"Tea?": ""}):
            with pytest.raises(HubError):
                m.answer(s.id, rid, "allow", bad)
        m.answer(s.id, rid, "allow", {"Tea?": "Yes"})
        await until(lambda: FakeClient.made[0].results)
        assert FakeClient.made[0].results[0].updated_input["answers"] == {"Tea?": "Yes"}
    run(tmp_path, scenario)


def test_stop_withdraws_requests_and_next_message_resumes(tmp_path):
    async def scenario(m):
        s = await m.create(str(tmp_path), "ask Bash")
        await until(lambda: s.pending)
        await m.stop(s.id)
        assert s.status == "stopped" and not s.pending
        await asyncio.gather(m.send(s.id, "one"), m.send(s.id, "two"))
        assert len(FakeClient.made) == 2, "two quick messages must share one process"
        assert FakeClient.made[0].options.session_id == s.id and FakeClient.made[1].options.resume == s.id
    run(tmp_path, scenario)


def test_sessions_survive_a_hub_restart(tmp_path):
    async def first(m):
        await m.create(str(tmp_path), "hello", "My task")

    async def second(m):
        (s,) = m.sessions.values()
        assert (s.name, s.status, s.started) == ("My task", "stopped", True)
    run(tmp_path, first)
    run(tmp_path, second)


def test_does_not_resume_a_session_open_in_a_terminal(tmp_path):
    async def scenario(m):
        s = await m.create(str(tmp_path), "hello")
        await m.stop(s.id)
        with pytest.raises(HubError, match="terminal"):
            await m.send(s.id, "again")
        assert len(FakeClient.made) == 1
    run(tmp_path, scenario, open_elsewhere=True)


def test_start_failure_is_reported(tmp_path):
    async def scenario(m):
        FakeClient.fail = True
        with pytest.raises(HubError, match="no login"):
            await m.create(str(tmp_path), "hello")
        assert [s.status for s in m.sessions.values()] == ["error"]
        with pytest.raises(HubError, match="Folder not found"):
            await m.create(str(tmp_path / "missing"), "hello")
    run(tmp_path, scenario)


def test_transcript_reading(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    sid = str(uuid.uuid4())
    folder = tmp_path / "projects" / "p"
    folder.mkdir(parents=True)

    def row(kind, content, **extra):
        return json.dumps({"type": kind, "message": {"content": content}, "timestamp": "2027-01-01T00:00:00Z", **extra})
    (folder / f"{sid}.jsonl").write_text("\n".join([
        row("user", "x" * transcripts.VIEW_BYTES),   # pushed out of the window
        row("user", "Fix it", gitBranch="feat/a"),
        row("assistant", [{"type": "text", "text": "subagent"}], isSidechain=True),
        row("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]),
        row("user", [{"type": "tool_result", "content": "secret output"}]),
        row("assistant", [{"type": "text", "text": "Done"}], gitBranch="feat/a"),
        '{"type": "assistant", "mess',               # still being written
    ]))
    assert [(e["role"], e["text"]) for e in transcripts.conversation(sid)] == [
        ("user", "Fix it"), ("tool", "ls"), ("assistant", "Done")]
    assert transcripts.summary(sid)["last_text"] == "Done" and transcripts.summary(sid)["branch"] == "feat/a"
    assert transcripts.conversation("../../etc/passwd") == []


@pytest.fixture
def app_client(tmp_path):
    state = {"fail": False}

    async def terminals():
        if state["fail"]:
            raise RuntimeError("claude is missing")
        return [{"id": "t1", "name": "Term", "cwd": "/x", "status": "working", "kind": "terminal", "started_at": 1}]
    app = create_app(tmp_path / "s.json", list_terminals=terminals, client_factory=FakeClient)
    with TestClient(app, base_url="http://localhost") as client:
        client.state = state
        yield client


def test_access_control(app_client):
    auth = {"Authorization": f"Bearer {hub_secret()}"}
    body = {"cwd": "/", "prompt": "x"}
    assert app_client.post("/api/sessions", json=body).status_code == 401
    assert app_client.post("/api/sessions", json=body, headers={**auth, "Origin": "https://evil.example"}).status_code == 403
    assert app_client.get("/", headers={"Host": "evil.example"}).status_code == 403
    assert not FakeClient.made
    for url, headers in (("/ws?token=wrong", {}), (f"/ws?token={hub_secret()}", {"Origin": "https://evil.example"})):
        with pytest.raises(WebSocketDisconnect):
            with app_client.websocket_connect(url, headers={"Host": "localhost", **headers}) as ws:
                ws.receive_json()


def test_board_lists_terminals_and_reports_failures(app_client):
    url = f"/ws?token={hub_secret()}"
    with app_client.websocket_connect(url, headers={"Host": "localhost"}) as ws:
        assert [s["id"] for s in ws.receive_json()["sessions"] if s.get("role") != "central"] == ["t1"]
    app_client.state["fail"] = True
    with app_client.websocket_connect(url, headers={"Host": "localhost"}) as ws:
        board = ws.receive_json()
        assert board["error"] == "claude is missing" and "t1" in [s["id"] for s in board["sessions"]]
    answer = app_client.post("/api/sessions/t1/messages", json={"text": "hi"}, headers={"Authorization": f"Bearer {hub_secret()}"})
    assert answer.status_code == 409


# -- central Claude ---------------------------------------------------------

def run_central(tmp_path, scenario, monkeypatch, rows=()):
    monkeypatch.setattr("hub.central.UPDATE_DELAY_SEC", 0)

    async def wrapped(manager):
        async def current_rows():
            return list(rows)
        central = Central(manager, tmp_path / "home", current_rows)
        pump = asyncio.create_task(central.run())
        try:
            await scenario(manager, central)
        finally:
            pump.cancel()
    run(tmp_path, wrapped)


def row(status, **extra):
    return {"id": "t1", "name": "Term", "kind": "interactive", "cwd": "/x", "status": status, "last_text": "All done", **extra}


async def decision(central, tool):
    return (await central._gate({"tool_name": tool}, None, None))["hookSpecificOutput"]["permissionDecision"]


def test_central_acts_only_in_the_users_turn(tmp_path, monkeypatch):
    async def scenario(m, c):
        seen = []

        async def slow_send(sid, text):
            c.session.status = "working"
            seen.append((text.split("\n")[0], await decision(c, "mcp__hub__start_session"), await decision(c, "SendMessage"),
                         await decision(c, "mcp__hub__list_sessions"), await decision(c, "Bash")))
            c.session.started, c.session.status = True, "idle"
            m.on_turn_end(c.session)
        monkeypatch.setattr(m, "send", slow_send)
        c.observe([row("working")])
        c.observe([row("idle")])
        await asyncio.sleep(0.05)
        assert not seen, "no model turn before the user has used the chat"
        c.ask("Start something")
        await until(lambda: len(seen) == 2)
        assert seen == [("Start something", "allow", "allow", "allow", "deny"),
                        ("[Hub update] 1 session(s) changed", "deny", "deny", "allow", "deny")]
        assert await decision(c, "SendMessage") == "deny", "a message from another session is not the user"
    run_central(tmp_path, scenario, monkeypatch)


def test_central_sends_one_message_at_a_time(tmp_path, monkeypatch):
    async def scenario(m, c):
        c.ask("ask Bash")
        await until(lambda: c.session.pending)
        c.ask("second")
        await asyncio.sleep(0.05)
        assert c.session.queued == ["second"] and FakeClient.made[0].inbox.empty()
        m.answer(c.session.id, next(iter(c.session.pending)), "deny")
        await until(lambda: not c.session.queued and c.session.status == "idle")
    run_central(tmp_path, scenario, monkeypatch)


def test_updates_are_dropped_when_stale_or_turned_off(tmp_path, monkeypatch):
    async def scenario(m, c):
        for status in ("working", "idle", "working"):
            c.observe([row(status)])
        assert not c._events
        c.set_auto_updates(False)
        c.observe([row("idle")])
        assert not c._events
        c.set_auto_updates(True)
        c.observe([row("working")])
        c.observe([row("needs_you", pending=[{"type": "permission", "tool": "Bash", "input": {"command": "git push"}}])])
        assert "git push" in c._events["t1"][1]
    run_central(tmp_path, scenario, monkeypatch)


def test_central_survives_a_restart(tmp_path, monkeypatch):
    ids = []

    async def scenario(m, c):
        ids.append(c.session.id)
        c.set_auto_updates(False)

    async def again(m, c):
        assert c.session.id == ids[0] and not c.session.auto_updates
        assert [s.role for s in m.sessions.values()] == ["central"]
    run_central(tmp_path, scenario, monkeypatch)
    run_central(tmp_path, again, monkeypatch)


# -- moving a terminal session ------------------------------------------------

def terminal_row(sid, **extra):
    return {"id": sid, "name": "Term", "cwd": "/elsewhere", "status": "idle", "kind": "terminal",
            "background": False, "pid": None, "started_at": 1, **extra}


def saved_session(tmp_path, monkeypatch, folder):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    sid = str(uuid.uuid4())
    project = tmp_path / "projects" / transcripts.project_key_for_directory(str(folder))
    project.mkdir(parents=True)
    rows = [{"type": "user", "cwd": "/elsewhere"}, {"type": "user", "cwd": str(folder)}]
    (project / f"{sid}.jsonl").write_text("\n".join(map(json.dumps, rows)))
    return sid


def test_move_resumes_from_the_original_folder(tmp_path, monkeypatch):
    sid = saved_session(tmp_path, monkeypatch, tmp_path)
    open_rows = [terminal_row(sid)]

    async def main():
        async def rows():
            return list(open_rows)

        async def close(_sid):
            open_rows.clear()
        board = Board(tmp_path / "hub" / "s.json", list_terminals=rows, client_factory=FakeClient, close_terminal=close)
        await board.move_to_hub(sid)
        await board.manager.send(sid, "go on")
        options = FakeClient.made[0].options
        assert (options.resume, options.cwd) == (sid, str(tmp_path))
        await board.manager.shutdown()
    asyncio.run(main())


@pytest.mark.parametrize("has_transcript", [True, False])
def test_failed_move_leaves_the_session_alone(tmp_path, monkeypatch, has_transcript):
    sid = saved_session(tmp_path, monkeypatch, tmp_path) if has_transcript else str(uuid.uuid4())
    closed = []

    async def main():
        async def rows():
            return [terminal_row(sid)]

        async def close(_sid):
            closed.append(_sid)
            raise CloseError("busy")
        board = Board(tmp_path / "hub" / "s.json", list_terminals=rows, client_factory=FakeClient, close_terminal=close)
        with pytest.raises(HubError):
            await board.move_to_hub(sid)
        assert sid not in board.manager.sessions
    asyncio.run(main())
    assert bool(closed) == has_transcript, "never close a session that can't be resumed"


def test_close_only_ends_an_idle_claude_process():
    def start(*args):
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", *args])
    claude, other = start("claude"), start()

    async def main():
        async def close(**extra):
            async def rows():
                return [terminal_row("t", **extra)]
            await close_terminal_session("t", rows)
        for bad in ({"pid": claude.pid, "status": "working"}, {"pid": claude.pid, "status": "needs_you"},
                    {"pid": claude.pid, "background": True}, {"pid": other.pid}, {"pid": None}, {"pid": os.getppid()}):
            with pytest.raises(CloseError):
                await close(**bad)
        assert claude.poll() is None and other.poll() is None
        reaper = asyncio.create_task(asyncio.to_thread(claude.wait))
        await close(pid=claude.pid)
        await reaper
        assert other.poll() is None
    try:
        asyncio.run(main())
    finally:
        for p in (claude, other):
            p.kill()
            p.wait()


def test_permission_mode_is_chosen_by_the_user_and_kept(tmp_path):
    async def scenario(m):
        s = await m.create(str(tmp_path), "hi", mode="acceptEdits")
        assert FakeClient.made[0].options.permission_mode == "acceptEdits"
        await m.set_mode(s.id, "auto")
        assert FakeClient.made[0].mode == "auto"
        await m.stop(s.id)
        await m.set_mode(s.id, "default")
        await m.send(s.id, "again")
        assert FakeClient.made[1].options.permission_mode == "default"
        for bad in ("bypassPermissions", "dontAsk", ""):
            with pytest.raises(HubError):
                await m.set_mode(s.id, bad)
            with pytest.raises(HubError):
                await m.create(str(tmp_path), "hi", mode=bad)
        await m.set_mode(s.id, "auto")
        assert json.loads((tmp_path / "s.json").read_text())[0]["mode"] == "auto"
    run(tmp_path, scenario)


def test_only_a_stopped_session_can_be_removed_with_its_checks(tmp_path):
    async def scenario(m):
        s = await m.create(str(tmp_path), "hi")
        with pytest.raises(HubError, match="Stop"):
            m.remove(s.id)
        check = await m.create(str(tmp_path), "check")
        check.parent = s.id
        await m.stop(s.id)
        with pytest.raises(HubError, match="Stop"):
            m.remove(s.id)
        await m.stop(check.id)
        m.remove(s.id)
        assert m.sessions == {} and json.loads((tmp_path / "s.json").read_text()) == []
    run(tmp_path, scenario)
