"""Freeing the disk space of finished tasks (utils/cleanup.py). Real git and database."""
from __future__ import annotations

import os
import time

import pytest

import config
from tests.test_checkout import add_file, coder, env, git, run  # noqa: F401
from utils import cleanup, sandbox

WEEKS = 30 * 86400


@pytest.fixture
def done(env, monkeypatch):  # noqa: F811
    """Task t1 finished 30 days ago; its branch is in the user's repository."""
    monkeypatch.setattr(config, "CLEANUP_AFTER_DAYS", 7)
    monkeypatch.setattr(config, "SANDBOX_STATE_DIR", str(env.tmp / "state"))
    env.db.create_task("t1", "add a thing", workspace_path=str(env.repo))
    assert run(env, "t1", coder(env, add_file))["status"] == "qa_passed"
    env.clone = env.tmp / "workspace" / "_checkouts" / "t1"
    age(env, "t1")
    return env


def age(env, tid, status=None):  # noqa: F811
    env.db._execute("UPDATE tasks SET updated_at = ?, status = COALESCE(?, status) WHERE task_id = ?",
                    (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - WEEKS)), status, tid))
    env.db._commit()


def test_a_finished_clone_is_deleted_and_the_result_stays(done):
    branch = done.db.get_task("t1")["agent_branch"]
    before = done.db.get_task("t1")["updated_at"]
    assert cleanup.run(done.db, dry_run=True) == [str(done.clone)] and done.clone.exists()
    assert cleanup.run(done.db) == [str(done.clone)] and not done.clone.exists()
    assert git(done.repo, "show", f"{branch}:t1.py") == "y = 2"
    task = done.db.get_task("t1")
    assert (task["workspace_path"], task["updated_at"]) == (str(done.repo), before)
    assert cleanup.run(done.db) == []


def test_the_task_and_later_ones_still_work_afterwards(done):
    cleanup.run(done.db)
    done.db.create_task("t2", "more", depends_on=["t1"])
    assert run(done, "t2", coder(done, add_file))["status"] == "qa_passed"
    assert {"t1.py", "t2.py"} <= set(os.listdir(done.db.get_task("t2")["workspace_path"]))
    done.db.update_task_fields("t1", status="pending")
    assert run(done, "t1", coder(done, lambda t, ws: open(f"{ws}/again.py", "w").close()))["status"] == "qa_passed"
    assert (done.clone / "again.py").exists()


def test_a_later_task_after_the_branch_was_merged_and_deleted(done):
    branch = done.db.get_task("t1")["agent_branch"]
    cleanup.run(done.db)
    git(done.repo, "merge", "-q", branch)
    git(done.repo, "branch", "-D", branch)
    done.db.create_task("t2", "more", depends_on=["t1"])
    assert run(done, "t2", coder(done, add_file))["status"] == "qa_passed"


def _recent(e):
    e.db.update_task_fields("t1", status="qa_passed")


def _uncommitted(e):
    (e.clone / "notes.txt").write_text("x")


def _unpublished(e):
    (e.clone / "more.py").write_text("x")
    git(e.clone, "add", "-A")
    git(e.clone, "commit", "-qm", "not in the user's repository")


def _failed_with_attempts(e):
    (e.clone / "t1.py").write_text("attempt")
    git(e.clone, "stash")
    age(e, "t1", "failed")


def _dependent(e):
    e.db.create_task("t2", "more", depends_on=["t1"])


def _source_gone(e):
    e.repo.rename(e.tmp / "moved")


def _open_pr(e):
    e.patch.setattr(config, "PR_FOLLOWUP_ENABLED", True)
    e.db.set_task_metadata("t1", {**e.db.get_task_metadata("t1"), "pull_request": {"open": True}})
    age(e, "t1")


def _unknown(e):
    e.db._execute("UPDATE tasks SET metadata_json = NULL")


def _off(e):
    e.patch.setattr(config, "CLEANUP_AFTER_DAYS", 0)


@pytest.mark.parametrize("why", [
    _recent, _uncommitted, _unpublished, _failed_with_attempts, _dependent, _source_gone,
    _open_pr, _unknown, _off, lambda e: age(e, "t1", "needs_input")])
def test_a_clone_that_may_still_be_needed_stays(done, why):
    why(done)
    assert cleanup.run(done.db) == [] and done.clone.exists()


def test_a_running_task_is_left_alone(done):
    assert cleanup.run(done.db, busy=lambda t: t == "t1") == [] and done.clone.exists()


def test_only_unused_packages_are_deleted(done):
    done.db.create_task("own", "no repository")         # not finished: keeps its packages
    from utils.workspace import resolve_task_workspace
    unfinished = resolve_task_workspace(done.db.get_task("own"))[0]
    old, used, waiting = (sandbox.state_dir(w) for w in ("/ws/old", "/ws/used", unfinished))
    other = os.path.join(config.SANDBOX_STATE_DIR, "something-else")
    os.makedirs(other)
    os.makedirs(os.path.join(old, "mod"))
    open(os.path.join(old, "mod", "f"), "w").close()
    os.chmod(os.path.join(old, "mod"), 0o555)           # like Go's module folders
    for d in (old, used, waiting, other):
        os.utime(d, (time.time() - WEEKS,) * 2)
    sandbox.state_dir("/ws/used")                       # used again just now
    assert old in cleanup.run(done.db)
    assert [os.path.exists(d) for d in (old, used, waiting, other)] == [False, True, True, True]


def test_a_workspace_without_a_repository_is_never_deleted(done):
    done.db.create_task("own", "no repository")
    ws = done.tmp / "workspace" / "own"
    ws.mkdir()
    (ws / "result.py").write_text("x")
    age(done, "own", "qa_passed")
    cleanup.run(done.db)
    assert (ws / "result.py").exists()
