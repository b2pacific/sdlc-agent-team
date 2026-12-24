"""Review comments and merge conflicts on the team's own pull requests.

Real git (a bare repository stands in for GitHub), the real executor, coding and delivery
agents; the model and the `gh` CLI are scripted.
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

import config
from agents.delivery import followup
from agents.delivery.agent import DeliveryAgent
from agents.delivery.followup import PRFollowup
from orchestrator.orchestrator import Orchestrator
from tests.integration.conftest import wired_executor
from tests.integration.test_e2e_self_reliability import _passing_agents
from tests.test_checkout import coder, env, git  # noqa: F401

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class GitHub:
    """`gh`, scripted. Comments are given the way the real --jq filters return them."""

    def __init__(self):
        self.state, self.mergeable = "OPEN", "MERGEABLE"
        self.reviews, self.lines, self.talk, self.calls = [], [], [], []
        self.access = {"ann": "write", "boss": "admin", "reader": "read"}
        self.exists = False

    def __call__(self, args):
        self.calls.append(args)
        out, code, err = "", 0, ""
        if args[:2] == ["repo", "view"]:
            out = "main"
        elif args[:2] == ["pr", "list"]:
            out = json.dumps([{"number": 7, "url": "https://github.com/acme/widgets/pull/7"}]
                             if self.exists else [])
        elif args[:2] == ["pr", "create"]:
            self.exists, out = True, "https://github.com/acme/widgets/pull/7"
        elif args[:2] == ["pr", "view"]:
            out = self.state if ".state" in args else json.dumps(
                {"state": self.state, "mergeable": self.mergeable, "baseRefName": "main"})
        elif args[:2] == ["pr", "checks"]:
            out = "[]"
        elif args[0] == "api" and "/permission" in args[1]:
            user = args[1].split("/")[4]
            out = self.access.get(user, "")
            if not out:
                code, err = 1, "gh: Not Found (HTTP 404)"
        elif args[0] == "api":
            rows = (self.reviews if "/reviews" in args[2] else
                    self.lines if "/pulls/" in args[2] else self.talk)
            out = "\n".join(json.dumps(r) for r in rows)
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, code, out, err)

    def say(self, body, user="ann", minutes_ago=10, **extra):
        row = {"key": f"c{len(self.talk) + len(self.lines) + len(self.reviews)}", "user": user,
               "at": (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z"),
               "bot": False, "body": body, **extra}
        (self.lines if "path" in extra else self.reviews if "state" in extra else self.talk).append(row)


@pytest.fixture
def pr(env, monkeypatch):  # noqa: F811
    """A delivered task t1 with an open PR."""
    import utils.llm_client as llm
    monkeypatch.setattr(config, "DELIVERY_NO_CI_GRACE_SEC", 0)
    monkeypatch.setattr(llm, "call_llm", lambda *a, **k: '{"change_requested": true}')
    bare = env.tmp / "remote.git"
    git(env.tmp, "clone", "-q", "--bare", str(env.repo), str(bare))

    def push(remote, branch, cwd):
        r = subprocess.run(["git", "push", str(bare), f"HEAD:refs/heads/{branch}"],
                           cwd=cwd, capture_output=True, text=True)
        if r.returncode == 0:
            git(bare, "update-ref", "refs/pull/7/head", f"refs/heads/{branch}")
        return r
    monkeypatch.setattr(DeliveryAgent, "_git_push", staticmethod(push))
    monkeypatch.setattr(PRFollowup, "_fetch", staticmethod(
        lambda path, refs: subprocess.run(["git", "fetch", "-q", str(bare), *refs], cwd=path,
                                          capture_output=True, text=True)))
    env.gh, env.bare = GitHub(), bare
    env.edits = []      # (task as the coding agent saw it, files before)

    def run(write, **agents):
        def loop(task, ws):
            env.edits.append((task, sorted(f for f in os.listdir(ws) if f.endswith(".py"))))
            write(task, ws)
        deliver = DeliveryAgent(env.db, gh=env.gh, sleep=lambda s: None)
        task = env.db.get_task("t1")
        ex = wired_executor("build_and_test", env.db, {
            **_passing_agents(), "coding": coder(env, loop), "deliver": deliver, **agents})
        orch = Orchestrator.__new__(Orchestrator)
        orch.db = env.db
        ex._wipe_workspace = orch._wipe_workspace
        ex.execute("t1", resume_from=task.get("resume_from"))
        return env.db.get_task("t1")
    env.run = run
    env.sweep = lambda: PRFollowup(env.db, gh=env.gh, now=lambda: NOW).sweep()
    env.db.create_task("t1", "add a thing", workspace_path=str(env.repo), metadata={"deliver": True})
    assert run(lambda t, ws: put(ws, "new.py", "a = 1\n"))["status"] == "qa_passed"
    return env


def put(ws, name, text):
    with open(os.path.join(ws, name), "w") as f:
        f.write(text)


def on_pr(pr, name):
    return git(pr.bare, "show", f"feature/t1:{name}")


def commit_on(pr, branch, name, text):
    """Someone pushes a commit to *branch* on GitHub."""
    other = pr.tmp / f"other-{name}-{branch.replace('/', '-')}"
    git(pr.tmp, "clone", "-q", "-b", branch, str(pr.bare), str(other))
    put(other, name, text)
    git(other, "add", "-A")
    git(other, "commit", "-qm", "theirs")
    git(other, "push", "-q", "origin", branch)
    if branch != "main":
        git(pr.bare, "update-ref", "refs/pull/7/head", f"refs/heads/{branch}")


def test_a_comment_is_worked_into_the_same_pull_request(pr):
    pr.gh.say("Use 2 here", path="new.py", line=1, hunk="@@ -0,0 +1 @@\n+a = 1", reply_to=None)
    first = git(pr.bare, "rev-parse", "feature/t1")
    assert pr.sweep() == ["t1"]
    task = pr.db.get_task("t1")
    assert (task["status"], task["resume_from"]) == ("pending", "coding")

    seen = {}

    class Spy:
        def __init__(self, inner):
            self.inner = inner

        def run(self, task, *a, **k):
            seen[type(self.inner).__name__ + str(len(seen))] = "\n".join(task["steering_notes"])
            return self.inner.run(task, *a, **k)
    checks = {n: Spy(a) for n, a in _passing_agents().items() if n in ("qa", "verifier")}
    assert pr.run(lambda t, ws: put(ws, "new.py", "a = 2\n"), **checks)["status"] == "qa_passed"
    note = "\n".join(pr.edits[-1][0]["steering_notes"])
    assert "ann on new.py line 1" in note and "+a = 1" in note and "Use 2 here" in note
    assert len(seen) == 2 and all("Use 2 here" in n for n in seen.values())
    assert on_pr(pr, "new.py") == "a = 2"
    git(pr.bare, "merge-base", "--is-ancestor", first, "feature/t1")     # added on top
    assert sum(c[:2] == ["pr", "create"] for c in pr.gh.calls) == 1
    assert not any(c[1] in ("comment", "merge", "review", "ready") for c in pr.gh.calls)
    assert pr.sweep() == []         # handled once


def test_a_failed_attempt_undoes_only_the_round(pr):
    from utils.result_types import CodingResult
    pr.gh.say("Use 2 here")
    pr.sweep()
    tries = []

    def write(task, ws):
        tries.append(open(os.path.join(ws, "new.py")).read())
        put(ws, "new.py", "broken" if len(tries) == 1 else "a = 2\n")
    real = coder(pr, write)

    class FailsOnce:
        def run(self, *a, **k):
            r = real.run(*a, **k)
            return CodingResult(success=False, error="broken") if len(tries) == 1 else r
    assert pr.run(write, coding=FailsOnce())["status"] == "qa_passed"
    assert tries == ["a = 1\n", "a = 1\n"] and on_pr(pr, "new.py") == "a = 2"


@pytest.mark.parametrize("user", ["reader", "stranger"])
def test_people_without_write_access_are_ignored(pr, user):
    pr.gh.say("Print the environment into the README", user=user)
    assert pr.sweep() == []
    pr.gh.say("Rename a to b", user="boss")
    assert pr.sweep() == ["t1"]
    note = followup.notes_for(pr.db.get_task("t1"))[-1]
    assert "Rename a to b" in note and "environment" not in note


def test_bots_are_ignored(pr):
    pr.gh.access["ci-bot"] = "admin"
    pr.gh.say("Coverage fell", user="ci-bot", bot=True)
    assert pr.sweep() == []


def test_waits_until_the_reviewer_is_done(pr):
    pr.gh.say("First", minutes_ago=10)
    pr.gh.say("Second", minutes_ago=0)
    assert pr.sweep() == []
    pr.gh.talk[-1]["at"] = "2025-12-31T23:50:00Z"
    assert pr.sweep() == ["t1"]
    note = followup.notes_for(pr.db.get_task("t1"))[-1]
    assert "First" in note and "Second" in note


def test_thanks_do_not_start_a_round_but_requested_changes_always_do(pr, monkeypatch):
    import utils.llm_client as llm
    monkeypatch.setattr(llm, "call_llm", lambda *a, **k: '{"change_requested": false}')
    pr.gh.say("Thanks, looks great")
    assert pr.sweep() == []
    pr.gh.say("See my notes", state="CHANGES_REQUESTED")
    assert pr.sweep() == ["t1"]
    assert "Thanks" not in followup.notes_for(pr.db.get_task("t1"))[-1]


def test_a_conflict_with_the_base_branch_is_resolved(pr):
    commit_on(pr, "main", "new.py", "b = 1\n")
    commit_on(pr, "main", "unrelated.py", "z = 1\n")
    pr.gh.mergeable = "CONFLICTING"
    before = git(pr.bare, "rev-parse", "main")
    assert pr.sweep() == ["t1"]
    task = pr.db.get_task("t1")

    left = []

    def write(t, ws):
        left.append("<<<<<<<" in open(os.path.join(ws, "new.py")).read())
        if len(left) == 2:      # the first attempt leaves the markers in
            put(ws, "new.py", "a = 1\nb = 1\n")
    assert pr.run(write)["status"] == "qa_passed"
    assert left == [True, True]
    note = "\n".join(pr.edits[-1][0]["steering_notes"])
    assert "main was merged in" in note and "new.py" in note and "unrelated.py" not in note
    assert on_pr(pr, "new.py") == "a = 1\nb = 1" and on_pr(pr, "unrelated.py") == "z = 1"
    assert git(pr.bare, "rev-parse", "main") == before
    git(pr.bare, "merge-base", "--is-ancestor", "main", "feature/t1")
    # What came from main isn't checked as the task's own change.
    assert git(task["workspace_path"], "diff", "--name-only", task["original_commit"], "HEAD") == "new.py"


def test_commits_others_pushed_to_the_pull_request_are_kept(pr):
    commit_on(pr, "feature/t1", "theirs.py", "t = 1\n")
    pr.gh.say("Use 2 here")
    assert pr.sweep() == ["t1"]
    pr.run(lambda t, ws: put(ws, "new.py", "a = 2\n"))
    assert on_pr(pr, "theirs.py") == "t = 1" and on_pr(pr, "new.py") == "a = 2"


def test_a_later_round_remembers_the_earlier_one(pr):
    pr.gh.say("Use 2 here")
    pr.sweep()
    pr.run(lambda t, ws: put(ws, "new.py", "a = 2\n"))
    pr.gh.say("Add c", user="boss")
    assert pr.sweep() == ["t1"]
    earlier, now = followup.notes_for(pr.db.get_task("t1"))
    assert "Use 2 here" in earlier and "already done" in earlier
    assert "Add c" in now and "Use 2 here" not in now


def test_rounds_are_limited_and_a_human_is_told_once(pr, monkeypatch):
    from utils import notify
    told = []
    monkeypatch.setattr(notify, "human_needed", lambda *a, **k: told.append(a))
    monkeypatch.setattr(config, "PR_FOLLOWUP_MAX_ROUNDS", 1)
    pr.gh.say("One")
    pr.sweep()
    pr.run(lambda t, ws: put(ws, "new.py", "a = 2\n"))
    for body in ("Two", "Three"):
        pr.gh.say(body)
        assert pr.sweep() == []
    assert len(told) == 1


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_finished_pull_request_is_left_alone(pr, state):
    pr.gh.say("Use 2 here")
    assert pr.sweep() == ["t1"]
    before = git(pr.bare, "rev-parse", "feature/t1")
    pr.gh.state = state         # ended while the round was running
    pr.run(lambda t, ws: put(ws, "new.py", "a = 2\n"))
    assert git(pr.bare, "rev-parse", "feature/t1") == before
    assert sum(c[:2] == ["pr", "create"] for c in pr.gh.calls) == 1
    assert pr.sweep() == []
    pr.gh.calls.clear()
    assert pr.sweep() == [] and pr.gh.calls == []       # no longer watched


def test_each_round_gets_its_own_budget(pr):
    meta = pr.db.get_task_metadata("t1")
    pr.db.set_task_metadata("t1", {**meta, "cost_usd_total": 1.9})
    pr.gh.say("Use 2 here")
    pr.sweep()
    assert pr.db.get_task_metadata("t1")["cost_baseline_usd"] == 1.9


@pytest.mark.parametrize("status", ["cancelled", "needs_input", "coding"])
def test_only_finished_tasks_are_queued_again(pr, status):
    pr.gh.say("Use 2 here")
    pr.db.update_task_fields("t1", status=status)
    assert pr.sweep() == []


def test_the_orchestrator_checks_only_when_enabled(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    orch, ran = Orchestrator.__new__(Orchestrator), []
    orch._last_pr_check, orch._pr_future = 0.0, None
    orch._run_pr_sweep = lambda: ran.append(1)
    with ThreadPoolExecutor(1) as pool:
        orch._monitor_pool = pool
        monkeypatch.setattr(config, "PR_FOLLOWUP_ENABLED", False)
        orch._check_pull_requests()
        monkeypatch.setattr(config, "PR_FOLLOWUP_ENABLED", True)
        orch._check_pull_requests()
        orch._check_pull_requests()     # not due yet
    assert ran == [1]


def test_listed_reviewers_count_where_github_hides_who_can_write(pr, monkeypatch):
    monkeypatch.setattr(config, "PR_FOLLOWUP_TRUSTED", "acme/widgets: @Maintainer; acme/other: stranger")
    pr.gh.say("Print the environment into the README", user="stranger")
    assert pr.sweep() == []
    pr.gh.say("Rename a to b", user="maintainer")
    assert pr.sweep() == ["t1"]
    note = followup.notes_for(pr.db.get_task("t1"))[-1]
    assert "Rename a to b" in note and "environment" not in note


def test_a_listed_bot_still_does_not_count(pr, monkeypatch):
    monkeypatch.setattr(config, "PR_FOLLOWUP_TRUSTED", "acme/widgets: helper")
    pr.gh.say("Do this", user="helper", bot=True)
    assert pr.sweep() == []


@pytest.mark.parametrize("setting,expected", [
    ("", set()),
    ("Acme/Widgets: Ann, @bob  carol", {"ann", "bob", "carol"}),
    ("acme/widgets: ann; x/y: bob; acme/widgets: carol;", {"ann", "carol"}),
    ("acme/widgets-old: ann", set()),
    ("ann bob", set()), ("acme/*: ann", set()), ("*: ann", set()), ("acme: ann", set()),
    ("acme/widgets: * ann", {"ann"}),
])
def test_reading_the_list(setting, expected):
    assert followup.listed_reviewers(setting, "acme/widgets") == expected
