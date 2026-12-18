"""Regression tests for the safety fixes from the repo audit.

Each test pins one way the app could be made to do damage:
  - risky shell commands must hit the approval gate (and refusal must stop them)
  - agents only get the workspace tools their capabilities allow
  - task ids can never point a workspace wipe outside workspace/
  - LLM-written commit messages are never parsed by a shell
  - other websites / non-local hosts cannot drive the chat server
  - the chat AI cannot approve its own safety prompts

Risky command strings are only ever pattern-matched here. The only commands
actually executed are `echo` and git inside a pytest temp directory.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from unittest import mock

import pytest

from utils.command_policy import check_command
from utils.risk_checker import RiskChecker
from utils.stage_context import StageContext, current_stage


# ---------------------------------------------------------------------------
# Risk rules
# ---------------------------------------------------------------------------

class _FakeDB:
    def __init__(self, preexisting=()):
        self._pre = set(preexisting)

    def get_risk_rules(self):
        return [
            {"rule_id": 1, "pattern": r"\brm\s", "description": "rm"},
            {"rule_id": 2, "pattern": r"git\s+push", "description": "push"},
            {"rule_id": 3, "pattern": r"DROP\s+TABLE", "description": "drop"},
        ]

    def get_preexisting_files(self, task_id):
        return set(self._pre)


def _rc(tmp_path, preexisting=()):
    return RiskChecker(_FakeDB(preexisting), "t1", str(tmp_path))


@pytest.mark.parametrize("cmd", [
    "rm -rf ~", "rm -rf ..", "rm -rf /", "rm -rf C:/Users", "rm -rf *",
    "echo hi && rm -rf build", "sudo rm -rf build", "rm -rf $HOME",
    "git push --force", "git push origin", "git push origin HEAD",
    "sqlite3 x.db 'DROP TABLE t'",
])
def test_risky_commands_need_approval(tmp_path, cmd):
    assert _rc(tmp_path).check_command(cmd) is not None


@pytest.mark.parametrize("cmd", ["rm untracked.py", "rm -rf build", "python -m pytest", "ls"])
def test_harmless_commands_pass(tmp_path, cmd):
    assert _rc(tmp_path).check_command(cmd) is None


def test_deleting_folder_with_original_files_needs_approval(tmp_path):
    assert _rc(tmp_path, ["src/app.py"]).check_command("rm -rf src") is not None
    assert _rc(tmp_path, ["app.py"]).check_command("rm -rf .") is not None


def test_policy_refuses_when_human_rejects(tmp_path):
    def check():
        return check_command("echo DROP TABLE t", str(tmp_path),
                             task_id="t1", agent="coding", db=_FakeDB()).allowed
    with mock.patch("utils.approval_gate.request_approval", return_value=False) as ask:
        assert not check()
    ask.assert_called_once()
    with mock.patch("utils.approval_gate.request_approval", return_value=True):
        assert check()


def test_run_shell_does_not_run_refused_command(tmp_path):
    from utils.step_executor import run_shell
    token = current_stage.set(StageContext(task_id="t1", agent="verifier", db=_FakeDB()))
    try:
        with mock.patch("utils.approval_gate.request_approval", return_value=False):
            res = run_shell("echo DROP TABLE t > ran.txt", cwd=str(tmp_path))
    finally:
        current_stage.reset(token)
    assert not res.ok and "blocked by policy" in res.stderr
    assert not (tmp_path / "ran.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe syntax")
def test_policy_understands_windows_commands(tmp_path):
    def check(cmd, **kw):
        with mock.patch("utils.approval_gate.request_approval", return_value=True):
            return check_command(cmd, str(tmp_path), task_id="t1", agent="x", db=_FakeDB(), **kw).allowed
    assert check("rmdir /s /q build")                      # switches are not paths
    assert check("dir > nul", read_only=True)
    assert check(f'rm "{str(tmp_path).upper()}\\a.txt"')   # case-insensitive paths
    assert not check("rmdir /s /q C:\\Windows")
    assert not check("echo x > C:\\Windows\\x.txt")
    for cmd in ("del a.txt", "move a b", "dir & copy a b", "Remove-Item a"):
        assert not check(cmd, read_only=True), cmd
    assert check("findstr move a.txt", read_only=True)


# ---------------------------------------------------------------------------
# Workspace tool gating
# ---------------------------------------------------------------------------

def _runner_for(agent, tmp_path):
    from utils.workspace_tools import WorkspaceToolRunner
    from utils.tool_runner import ToolRunner
    token = current_stage.set(StageContext(task_id="t1", agent=agent, db=_FakeDB()))
    try:
        return WorkspaceToolRunner(str(tmp_path), base_runner=ToolRunner(allowed_tools=[]))
    finally:
        current_stage.reset(token)


def _workspace_tool_names(runner):
    return {d["function"]["name"] for d in runner.definitions}


def test_pm_can_read_but_not_run_or_write(tmp_path):
    runner = _runner_for("pm", tmp_path)
    assert _workspace_tool_names(runner) == {"read_workspace_file"}
    assert "error" in runner.execute("run_workspace_command", {"command": "echo hi"})
    assert "error" in runner.execute("write_workspace_file", {"path": "x", "content": "y"})
    assert not (tmp_path / "x").exists()


def test_reviewer_can_run_but_not_write(tmp_path):
    names = _workspace_tool_names(_runner_for("reviewer", tmp_path))
    assert "run_workspace_command" in names
    assert "write_workspace_file" not in names


@pytest.mark.parametrize("agent", ["coding", "qa"])
def test_builders_get_all_workspace_tools(tmp_path, agent):
    names = _workspace_tool_names(_runner_for(agent, tmp_path))
    assert {"read_workspace_file", "write_workspace_file",
            "run_workspace_command", "run_command"} <= names


# ---------------------------------------------------------------------------
# Task ids
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["..", ".", "C:\\Users\\me", "/etc", "a/b", "", "-x", "a b", None])
def test_bad_task_ids_rejected(bad):
    from db.manager import is_valid_task_id
    assert not is_valid_task_id(bad)


@pytest.mark.parametrize("good", ["task1", "chat-1a2b3c4d", "sched_daily_3", "p__sub-1", "brief.v2"])
def test_normal_task_ids_accepted(good):
    from db.manager import is_valid_task_id
    assert is_valid_task_id(good)


def test_create_task_refuses_path_like_id(tmp_path):
    from db.schema import init_db
    from db.manager import DatabaseManager
    init_db(str(tmp_path / "t.db"))
    db = DatabaseManager(str(tmp_path / "t.db"))
    with pytest.raises(ValueError):
        db.create_task("..", "anything")
    assert not db.task_exists("..")


# ---------------------------------------------------------------------------
# Git commit message
# ---------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_commit_message_is_not_parsed_by_a_shell(tmp_path, monkeypatch):
    from agents.coding import git_manager
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "t")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "t@t")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "f.txt").write_text("x")
    msg = 'fix: escape "&" and `whoami` $(echo hi)'
    monkeypatch.setattr(git_manager, "_generate_commit_message", lambda *a: msg)
    git_manager.commit_changes("t1", str(tmp_path))
    log = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=tmp_path,
                         capture_output=True, text=True).stdout.strip()
    assert log == msg


# ---------------------------------------------------------------------------
# Chat server
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("host,origin,allowed", [
    ("localhost:8000", "http://localhost:8000", True),
    ("127.0.0.1:8000", None, True),
    ("localhost:8000", "https://evil.example", False),
    ("evil.example:8000", "http://evil.example:8000", False),  # DNS rebinding
    ("192.168.1.5:8000", None, False),  # LAN address not in CHAT_ALLOWED_ORIGINS
])
def test_host_and_origin_checks(host, origin, allowed):
    from chat.auth import host_allowed, origin_allowed
    assert (host_allowed(host) and origin_allowed(origin, host)) is allowed


def test_websocket_from_other_site_is_closed():
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    import chat.server as srv
    client = TestClient(srv.app, base_url="http://localhost:8000")  # no lifespan: no DB needed
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("ws://localhost:8000/ws", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_text()


def test_http_from_other_site_is_forbidden():
    from fastapi.testclient import TestClient
    import chat.server as srv
    client = TestClient(srv.app, base_url="http://localhost:8000")
    r = client.post("/chat", json={"message": "hi"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_chat_ai_has_no_approve_tool():
    from agents.chat.agent import CHAT_TOOLS
    assert "approve_task" not in {t["function"]["name"] for t in CHAT_TOOLS}


# ---------------------------------------------------------------------------
# Windows delete commands and rule seeding
# ---------------------------------------------------------------------------

def _seeded_db(tmp_path):
    from db.schema import init_db
    from db.manager import DatabaseManager
    from main import seed_risk_rules
    init_db(str(tmp_path / "t.db"))
    db = DatabaseManager(str(tmp_path / "t.db"))
    seed_risk_rules(db)
    return db


@pytest.mark.parametrize("cmd", [
    "del /s /q build", "erase old.txt", "rd /s /q build",
    "Remove-Item -Recurse -Force build", "cmd /c del x.txt",
])
def test_windows_delete_commands_need_approval(tmp_path, cmd):
    db = _seeded_db(tmp_path)
    assert RiskChecker(db, "t1", str(tmp_path)).check_command(cmd) is not None


def test_seeding_adds_new_defaults_to_an_existing_database(tmp_path):
    from main import DEFAULT_RISK_RULES, seed_risk_rules
    db = _seeded_db(tmp_path)
    db._execute("DELETE FROM risk_rules WHERE pattern LIKE '%Remove-Item%'")
    seed_risk_rules(db)
    assert {p for _, p, _ in DEFAULT_RISK_RULES} <= db.risk_rule_patterns()
    seed_risk_rules(db)  # idempotent: no duplicates
    assert len(db.get_risk_rules()) == len(DEFAULT_RISK_RULES)


def test_rm_absolute_path_inside_workspace_is_understood(tmp_path):
    inside = os.path.join(str(tmp_path), "build", "out.txt")
    assert _rc(tmp_path).check_command(f'rm "{inside}"') is None
    assert _rc(tmp_path, ["build/out.txt"]).check_command(f'rm "{inside}"') is not None
    outside = os.path.join(os.path.dirname(str(tmp_path)), "other.txt")
    assert _rc(tmp_path).check_command(f'rm "{outside}"') is not None


# ---------------------------------------------------------------------------
# Monitor sweep runs in the background
# ---------------------------------------------------------------------------

def test_monitor_sweep_does_not_block_the_loop():
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from orchestrator.orchestrator import Orchestrator

    release = threading.Event()
    calls = []

    class _SlowMonitor:
        def run(self, action):
            calls.append(action)
            release.wait(5)
            return mock.Mock(alerts_fired=0, alerts=[])

    orch = object.__new__(Orchestrator)
    orch._monitor = _SlowMonitor()
    orch._monitor_pool = ThreadPoolExecutor(max_workers=1)
    orch._monitor_future = None
    orch._last_monitor_check = 0.0
    try:
        start = time.time()
        orch._check_monitors()
        assert time.time() - start < 1          # returned while the sweep runs
        orch._last_monitor_check = 0.0          # due again, but still running
        orch._check_monitors()
        release.set()
        orch._monitor_future.result(timeout=5)
        assert calls == ["check_all"]           # never doubled
    finally:
        release.set()
        orch._monitor_pool.shutdown(wait=True)


# ---------------------------------------------------------------------------
# Chat login
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["/ws", "/ws?token=wrong"])
def test_missing_or_wrong_password_closes_with_4401(monkeypatch, url):
    """The page shows its login box on 4401, so the code must reach the browser
    (close after accept) and nothing may be sent before it."""
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    import chat.server as srv
    monkeypatch.setattr("chat.auth._cached", "right")
    client = TestClient(srv.app, base_url="http://localhost:8000")
    with client.websocket_connect("ws://localhost:8000" + url) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
    assert exc.value.code == 4401


# ---------------------------------------------------------------------------
# Line endings and login errors
# ---------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_scrubbed_git_keeps_the_users_line_ending_setting(tmp_path, monkeypatch):
    """An untouched CRLF checkout must not look modified to the agents."""
    from utils import safe_env
    cfg = tmp_path / "user.cfg"
    cfg.write_text("[user]\n\tname = t\n\temail = t@t\n[core]\n\tautocrlf = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setattr(safe_env, "_git_config_path", None)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "f.txt").write_bytes(b"a\r\nb\r\n")
    for args in (["init", "-q"], ["add", "f.txt"], ["commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    out = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True,
                         text=True, env=safe_env.trusted_git_env()).stdout
    assert out == ""


def _collect(is_error, text):
    import asyncio
    sdk = pytest.importorskip("claude_agent_sdk")
    from utils.llm_client import _collect_final_text

    async def stream():
        yield sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                is_error=is_error, num_turns=1, session_id="s", result=text)
    return asyncio.run(_collect_final_text(stream(), 10, 10, 10))


def test_login_error_is_never_used_as_an_answer():
    from orchestrator.failure_classifier import FailureKind, classify_stage_failure
    from utils.llm_client import LlmAuthError
    with pytest.raises(LlmAuthError) as exc:
        _collect(True, "Failed to authenticate: this login reached its time limit")
    assert classify_stage_failure(exc.value)[0] is FailureKind.ABORT
    assert _collect(False, "How to authenticate users") == "How to authenticate users"
