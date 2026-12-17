"""Phase 3 — delivery: push the agent branch, open a draft PR, watch CI.

git runs for real (pushes go to a local bare repository standing in for
GitHub); the `gh` CLI is scripted so PR/CI behaviour can be driven
deterministically and every call can be inspected for the hard rules.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from agents.delivery.agent import DeliveryAgent, parse_github_remote, _pr_title


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """External workspace on an agent branch, origin = github.com URL, pushes
    redirected to a local bare repo."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(ws, "init", "-q", "-b", "main")
    (ws / "app.py").write_text("v1\n")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-qm", "base")
    base = _git(ws, "rev-parse", "HEAD")
    _git(ws, "remote", "add", "origin", "git@github.com:acme/widgets.git")
    _git(ws, "checkout", "-q", "-b", "feat/lru")
    (ws / "app.py").write_text("v2\n")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-qm", "feat: add LRU cache")

    pushes = []

    def fake_push(remote, branch, cwd):
        pushes.append((remote, branch))
        target = str(bare) if remote == "origin" else remote
        argv = ["git", "push", "--set-upstream", target, f"HEAD:refs/heads/{branch}"]
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True)

    monkeypatch.setattr(DeliveryAgent, "_git_push", staticmethod(fake_push))
    task = {"task_id": "t1", "description": "Implement an LRU cache. With tests.\nDeliver: pr",
            "workspace_path": str(ws), "original_commit": base}
    return {"ws": ws, "bare": bare, "task": task, "pushes": pushes}


class FakeGH:
    """Scripted `gh`. checks: list of successive `pr checks` JSON payloads."""

    def __init__(self, checks=None, existing_pr=None, create_ok=True):
        self.calls = []
        self._checks = list(checks or [[]])
        self._existing = existing_pr
        self._create_ok = create_ok

    def __call__(self, args):
        self.calls.append(args)
        out, rc = "", 0
        if args[:2] == ["repo", "view"]:
            out = "main"
        elif args[:2] == ["pr", "list"]:
            out = json.dumps([self._existing] if self._existing else [])
        elif args[:2] == ["pr", "create"]:
            if not self._create_ok:
                return subprocess.CompletedProcess(args, 1, "", "GraphQL: no permission")
            body = open(args[args.index("--body-file") + 1]).read()
            self.body = body
            out = "https://github.com/acme/widgets/pull/7"
        elif args[:2] == ["pr", "checks"]:
            out = json.dumps(self._checks.pop(0) if len(self._checks) > 1 else self._checks[0])
        elif args[:2] == ["run", "view"]:
            out = "Traceback...\nAssertionError: expected 3 got 2\n"
        elif args[:2] == ["repo", "fork"]:
            out = ""
        return subprocess.CompletedProcess(args, rc, out, "")


def _agent(gh, clock_step=30):
    t = {"now": 0.0}

    def clock():
        return t["now"]

    def sleep(sec):
        t["now"] += sec

    return DeliveryAgent(gh=gh, sleep=sleep, clock=clock)


def _assert_hard_rules(gh, pushes):
    flat = [" ".join(a) for a in gh.calls]
    assert not any(" merge" in c or c.startswith("pr merge") for c in flat), flat
    creates = [a for a in gh.calls if a[:2] == ["pr", "create"]]
    assert all("--draft" in a for a in creates)


# --------------------------------------------------------------------------- unit
@pytest.mark.parametrize("url,expected", [
    ("git@github.com:acme/widgets.git", ("acme", "widgets")),
    ("https://github.com/acme/widgets", ("acme", "widgets")),
    ("https://x-access-token:abc@github.com/acme/widgets.git", ("acme", "widgets")),
    ("ssh://git@github.com/acme/widgets.git", ("acme", "widgets")),
    ("git@gitlab.com:acme/widgets.git", None),
    ("", None),
])
def test_parse_github_remote(url, expected):
    assert parse_github_remote(url) == expected


def test_pr_title_truncates_on_a_word_boundary():
    t = {"task_id": "t", "description":
         "Add a `multiply(a, b)` function to calc.py that returns the product, with "
         "pytest tests covering positive numbers, zero and negative numbers."}
    title = _pr_title(t)
    assert len(title) <= 72 and title.endswith("…")
    assert title == "Add a `multiply(a, b)` function to calc.py that returns the product…"


def test_pr_body_omits_directive_lines(repo):
    gh = FakeGH(checks=[[{"name": "ci", "bucket": "pass"}]])
    _agent(gh).run(repo["task"])
    task_section = gh.body.split("## Changes")[0]
    assert "Deliver: pr" not in task_section and "Implement an LRU cache" in task_section


def test_changes_without_original_commit_exclude_base_history(repo):
    """No recorded start commit: list commits relative to the target branch."""
    _git(repo["ws"], "update-ref", "refs/remotes/origin/main", "main")
    task = dict(repo["task"]); task.pop("original_commit")
    body = DeliveryAgent()._pr_body(task, str(repo["ws"]), None, None, base_branch="main")
    changes = body.split("## Changes")[1].split("## Verification")[0]
    assert "feat: add LRU cache" in changes and "base" not in changes


def test_pr_title_skips_directive_lines():
    t = {"task_id": "t", "description": "Pipeline type: build_and_test\nDeliver: pr\n"
                                         "Implement an LRU cache. With tests."}
    assert _pr_title(t) == "Implement an LRU cache"


@pytest.mark.parametrize("task,default,expected", [
    ({"metadata_json": json.dumps({"deliver": True}), "description": "x"}, False, True),
    ({"metadata_json": json.dumps({"deliver": False}), "description": "Deliver: pr"}, True, False),
    ({"description": "Fix it\nDeliver: pr"}, False, True),
    ({"description": "Fix it"}, False, False),
    ({"description": "Fix it"}, True, True),
])
def test_delivery_opt_in(monkeypatch, task, default, expected):
    import config
    from orchestrator.skip_predicates import delivery_requested
    monkeypatch.setattr(config, "DELIVERY_DEFAULT", default)
    assert delivery_requested(task) is expected


# --------------------------------------------------------------------------- agent
class TestDeliveryAgent:
    def test_skips_without_github_remote(self, tmp_path):
        ws = tmp_path / "local"
        ws.mkdir()
        _git(ws, "init", "-q")
        res = _agent(FakeGH()).run({"task_id": "t", "description": "x",
                                    "workspace_path": str(ws)})
        assert res.status == "skipped" and "no GitHub 'origin' remote" in res.summary

    def test_refuses_when_default_branch_unknown(self, repo):
        """`gh` failing must not mean "assume main": the branch could be the
        real default (develop) and the push would land on it."""
        _git(repo["ws"], "checkout", "-q", "-b", "develop")
        gh = FakeGH()
        orig = gh.__call__

        def failing(args):
            if args[:2] == ["repo", "view"]:
                return subprocess.CompletedProcess(args, 1, "", "gh: not logged in")
            return orig(args)
        res = _agent(failing).run(repo["task"])
        assert res.status == "error" and "default branch" in res.error
        assert repo["pushes"] == []

    def test_refuses_default_branch(self, repo):
        _git(repo["ws"], "checkout", "-q", "main")
        gh = FakeGH()
        res = _agent(gh).run(repo["task"])
        assert res.status == "error" and "Refusing" in res.error
        assert repo["pushes"] == []

    def test_happy_path_pushes_and_opens_draft_pr(self, repo, monkeypatch):
        from utils import decider
        monkeypatch.setattr(decider, "decisions_for", lambda db, tid: [
            {"decision": "answer", "stage": "verifier", "answer": "treat capacity=0 as no-op",
             "assumption": "no-op is acceptable"}])
        gh = FakeGH(checks=[[{"name": "pytest", "bucket": "pending"}],
                            [{"name": "pytest", "bucket": "pass", "link": ""}]])
        res = DeliveryAgent(db=object(), gh=gh, sleep=lambda s: None).run(
            repo["task"], qa_summary={"overall_status": "passed", "summary": "18 passed"},
            verifier_summary={"verdict": "verified", "summary": "ok"})
        assert res.status == "delivered" and res.ci_status == "passed"
        assert res.pr_url.endswith("/pull/7") and res.pr_number == 7
        assert _git(repo["bare"], "--git-dir=.", "log", "--format=%s", "-1", "feat/lru") == "feat: add LRU cache"
        assert "## Decisions made without a human" in gh.body
        assert "treat capacity=0 as no-op" in gh.body and "**passed**" in gh.body
        assert "will not be merged automatically" in gh.body
        create = next(a for a in gh.calls if a[:2] == ["pr", "create"])
        assert create[create.index("--head") + 1] == "feat/lru"
        assert create[create.index("--base") + 1] == "main"
        _assert_hard_rules(gh, repo["pushes"])

    def test_reuses_existing_open_pr(self, repo):
        gh = FakeGH(existing_pr={"number": 3, "url": "https://github.com/acme/widgets/pull/3"},
                    checks=[[{"name": "ci", "bucket": "pass"}]])
        res = _agent(gh).run(repo["task"])
        assert res.pr_number == 3
        assert not any(a[:2] == ["pr", "create"] for a in gh.calls)

    def test_ci_failure_returns_logs_for_coding(self, repo):
        gh = FakeGH(checks=[[{"name": "pytest", "bucket": "fail",
                              "link": "https://github.com/acme/widgets/actions/runs/99/job/1"}]])
        res = _agent(gh).run(repo["task"])
        assert res.status == "ci_failed" and res.ci_status == "failed"
        assert "expected 3 got 2" in res.error and "pull/7" in res.error
        assert ["run", "view", "99", "--repo", "acme/widgets", "--log-failed"] in gh.calls
        from orchestrator.failure_predicates import delivery_ci_failed
        assert delivery_ci_failed(res) is True

    def test_no_ci_configured(self, repo, monkeypatch):
        import config
        monkeypatch.setattr(config, "DELIVERY_NO_CI_GRACE_SEC", 60)
        res = _agent(FakeGH(checks=[[]])).run(repo["task"])
        assert res.status == "delivered" and res.ci_status == "none"

    def test_ci_timeout(self, repo, monkeypatch):
        import config
        monkeypatch.setattr(config, "DELIVERY_CI_TIMEOUT_SEC", 100)
        res = _agent(FakeGH(checks=[[{"name": "slow", "bucket": "pending"}]])).run(repo["task"])
        assert res.ci_status == "timeout" and res.status == "delivered"
        from orchestrator.failure_predicates import delivery_ci_failed
        assert delivery_ci_failed(res) is False

    def test_push_denied_falls_back_to_fork(self, repo, monkeypatch, tmp_path):
        import config
        monkeypatch.setattr(config, "GITHUB_USERNAME", "me")
        fork_bare = tmp_path / "fork.git"
        subprocess.run(["git", "init", "-q", "--bare", str(fork_bare)], check=True)

        def push(remote, branch, cwd):
            repo["pushes"].append((remote, branch))
            if remote == "origin":
                return subprocess.CompletedProcess([], 128, "", "ERROR: Permission to acme/widgets.git denied to me.")
            assert remote == "git@github.com:me/widgets.git"
            return subprocess.run(["git", "push", str(fork_bare), f"HEAD:refs/heads/{branch}"],
                                  cwd=cwd, capture_output=True, text=True)

        monkeypatch.setattr(DeliveryAgent, "_git_push", staticmethod(push))
        gh = FakeGH(checks=[[{"name": "ci", "bucket": "pass"}]])
        res = _agent(gh).run(repo["task"])
        assert res.status == "delivered"
        create = next(a for a in gh.calls if a[:2] == ["pr", "create"])
        assert create[create.index("--head") + 1] == "me:feat/lru"
        assert any(a[:2] == ["repo", "fork"] for a in gh.calls)

    def test_push_error_is_not_retried_by_coding(self, repo, monkeypatch):
        monkeypatch.setattr(DeliveryAgent, "_git_push", staticmethod(
            lambda r, b, c: subprocess.CompletedProcess([], 1, "", "fatal: could not read from remote")))
        res = _agent(FakeGH()).run(repo["task"])
        assert res.status == "error" and "push" in res.error
        from orchestrator.failure_predicates import delivery_ci_failed
        assert delivery_ci_failed(res) is False

    def test_commits_pending_changes_before_push(self, repo, monkeypatch):
        from agents.coding import git_manager
        monkeypatch.setattr(git_manager, "_generate_commit_message", lambda *a: "chore: pending")
        (repo["ws"] / "extra.py").write_text("x = 1\n")
        res = _agent(FakeGH(checks=[[{"name": "ci", "bucket": "pass"}]])).run(repo["task"])
        assert res.status == "delivered" and res.warnings
        assert _git(repo["bare"], "--git-dir=.", "log", "--format=%s", "-1", "feat/lru") == "chore: pending"

    def test_real_push_argv_has_no_force(self, monkeypatch, tmp_path):
        seen = {}
        monkeypatch.setattr(subprocess, "run",
                            lambda argv, **k: seen.setdefault("argv", argv) and
                            subprocess.CompletedProcess(argv, 0, "", ""))
        DeliveryAgent._git_push("origin", "feat/x", str(tmp_path))
        argv = seen["argv"]
        assert argv[:2] == ["git", "push"]
        assert not any(a in argv for a in ("-f", "--force", "--force-with-lease", "--mirror"))
        assert not any(a.startswith("+") for a in argv)


# --------------------------------------------------------------------------- pipeline
class TestDeliveryInPipeline:
    def test_ci_failure_loops_to_coding_without_wipe(self, tmp_path, monkeypatch):
        import orchestrator.pipeline_executor as pe
        import utils.workspace as uw
        from db.schema import initialize_db
        from db.manager import DatabaseManager
        from utils.result_types import DeliveryResult
        from tests.integration.conftest import wired_executor
        from tests.integration.test_e2e_self_reliability import _passing_agents, ScriptedAgent

        monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path / "out"))
        monkeypatch.setattr(pe, "WORKSPACE_DIR", str(tmp_path / "ws"))
        monkeypatch.setattr(uw, "WORKSPACE_DIR", str(tmp_path / "ws"))
        initialize_db(str(tmp_path / "d.db"))
        db = DatabaseManager(str(tmp_path / "d.db"))
        db.create_task("d1", "build it", metadata={"deliver": True})

        agents = _passing_agents()
        agents["deliver"] = ScriptedAgent(
            DeliveryResult(status="ci_failed", ci_status="failed", pr_url="u",
                           error="CI FAILED: expected 3 got 2"),
            DeliveryResult(status="delivered", ci_status="passed", pr_url="u", pr_number=7),
        )
        wipes = []
        ex = wired_executor("build_and_test", db, agents)
        monkeypatch.setattr(ex, "_wipe_workspace", lambda tid: wipes.append(tid))
        ex.execute("d1")

        assert db.get_task("d1")["status"] == "qa_passed"
        assert agents["deliver"].calls == 2 and agents["coding"].calls == 2
        assert wipes == []                                    # pushed commits kept
        assert "expected 3 got 2" in (db.get_task("d1")["last_error"] or "")
        out = json.load(open(tmp_path / "out" / "d1.json"))
        assert out["result"]["pr_number"] == 7
        assert out["verification"]["verdict"] == "verified"

    def test_not_requested_is_skipped_and_result_kept(self, tmp_path, monkeypatch):
        import orchestrator.pipeline_executor as pe
        import utils.workspace as uw
        from db.schema import initialize_db
        from db.manager import DatabaseManager
        from tests.integration.conftest import wired_executor
        from tests.integration.test_e2e_self_reliability import _passing_agents, ScriptedAgent
        from utils.result_types import DeliveryResult

        monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path / "out"))
        monkeypatch.setattr(uw, "WORKSPACE_DIR", str(tmp_path / "ws"))
        initialize_db(str(tmp_path / "d.db"))
        db = DatabaseManager(str(tmp_path / "d.db"))
        db.create_task("d2", "build it")
        agents = _passing_agents()
        agents["deliver"] = ScriptedAgent(DeliveryResult(status="delivered"))
        wired_executor("build_and_test", db, agents).execute("d2")
        assert agents["deliver"].calls == 0
        out = json.load(open(tmp_path / "out" / "d2.json"))
        assert out["result"]["verdict"] == "verified"       # not blanked by skipped deliver


def test_pr_body_file_is_utf8(tmp_path, monkeypatch):
    """Windows defaults to a legacy code page, which can't write an emoji and
    would garble the dashes every PR body contains."""
    seen = {}

    def gh(args):
        if args[:2] == ["pr", "create"]:
            with open(args[args.index("--body-file") + 1], "rb") as f:
                seen["body"] = f.read().decode("utf-8")
            return subprocess.CompletedProcess(args, 0, "https://github.com/o/r/pull/7\n", "")
        return subprocess.CompletedProcess(args, 0, "[]", "")

    agent = DeliveryAgent(gh=gh)
    monkeypatch.setattr(agent, "_pr_body", lambda *a, **k: "Add caf\u00e9 \u2014 \U0001f680")
    _, number, err = agent._ensure_draft_pr(
        {"task_id": "t1", "description": "x"}, "o/r", "main", "b", "b", str(tmp_path), None, None)
    assert (number, err) == (7, None)
    assert seen["body"] == "Add caf\u00e9 \u2014 \U0001f680"
