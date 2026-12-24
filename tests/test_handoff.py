"""A task must start with the finished work of the tasks it depends on, and work done
side by side must not silently overwrite each other. Real git and sandbox, fake LLM."""
from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

import pytest

import agents.coding.agent as mod
import agents.decomposer.agent as dc
from agents.coding import git_manager as gm
from orchestrator.orchestrator import Orchestrator
from tests.integration.conftest import db  # noqa: F401
from utils.result_types import DecompositionResult, SubTaskSpec


@pytest.fixture()
def team(db, tmp_path, monkeypatch):  # noqa: F811
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr("config.WORKSPACE_DIR", str(root))
    monkeypatch.setattr("utils.workspace.WORKSPACE_DIR", str(root))
    monkeypatch.setattr(gm, "_generate_commit_message", lambda *a: "feat: x")
    monkeypatch.setattr("utils.build_check.run_build_check", lambda *a, **k: (True, ""))
    seen = []

    def code(task_id, files, deps=()):
        """Run the coding agent; the "model" writes *files*."""
        if not db.task_exists(task_id):
            db.create_task(task_id, f"do {task_id}", depends_on=list(deps))

        def loop(task, workspace_path, **_):
            seen.append(task)
            for name, text in files.items():
                with open(os.path.join(workspace_path, name), "w") as f:
                    f.write(text)
            return {"success": True, "summary": "ok"}
        monkeypatch.setattr(mod, "run_coding_loop", loop)
        return mod.CodingAgent(db).run(db.get_task(task_id))
    code.db, code.root, code.seen = db, root, seen
    return code


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def test_work_is_handed_on_and_clashes_must_be_resolved(team):
    assert team("base", {"shared.py": "x = 1\n"}).success
    assert team("a", {"a.py": "a\n", "app.py": "A\n"}, ["base"]).success
    assert team("b", {"b.py": "b\n", "app.py": "B\n"}, ["base"]).success
    (team.root / "b" / "late.py").write_text("never committed\n")

    ignored = team("join", {"join.py": "j\n"}, ["a", "b"])
    ws = team.root / "join"
    assert {"shared.py", "a.py", "b.py", "app.py", "late.py"} <= set(os.listdir(ws))
    text = (ws / "app.py").read_text()
    assert "A" in text and "B" in text                          # nothing was lost
    note = team.seen[-1]["handoff_note"]
    assert "do a" in note and "app.py" in note and "shared.py" not in note
    assert not ignored.success and "app.py" in ignored.error

    # A failed attempt deletes the workspace; the next one must get the work again.
    Orchestrator._wipe_workspace(SimpleNamespace(db=team.db), "join")
    assert not ws.exists()
    fixed = team("join", {"app.py": "A\nB\n"})
    assert fixed.success, fixed.error
    start = team.db.get_task("join")["original_commit"]
    assert _git(ws, "diff", "--name-only", start) == "app.py"   # only its own change
    assert _git(ws, "status", "--porcelain") == ""
    assert not list(team.root.glob("*/.git/handoff.bundle"))


def test_independent_work_merges_cleanly_and_only_once(team):
    team("a", {"a.py": "a\n"})
    team("b", {"b.py": "b\n"})
    assert team("join", {"j.py": "j\n"}, ["a", "b"]).success
    start = team.db.get_task("join")["original_commit"]
    assert team("join", {"j.py": "j2\n"}).success               # sent back by QA
    assert team.db.get_task("join")["original_commit"] == start
    assert {"a.py", "b.py", "j.py"} <= set(os.listdir(team.root / "join"))


def test_failed_merge_is_an_error_not_a_silent_gap(team, monkeypatch):
    team("a", {"a.py": "a\n"})

    def broken(*_):
        raise RuntimeError("could not merge the work of a")
    monkeypatch.setattr(mod, "merge_workspace", broken)
    res = team("next", {"n.py": "n\n"}, ["a"])
    assert not res.success and "work of a" in res.error


def _split(db, parent, subs):  # noqa: F811
    agent = dc.DecomposerAgent(db)
    return agent._materialize(parent, 0, DecompositionResult(
        should_decompose=True, needs_build=True, subtasks=agent._sanitize(subs)))


def test_sub_tasks_keep_the_project_and_take_turns_in_it(db, tmp_path):  # noqa: F811
    db.create_task("p", "x", workspace_path=str(tmp_path))
    ids = _split(db, "p", [SubTaskSpec(sub_id=i, description=i) for i in ("a", "b", "c")])
    assert {db.get_task(i)["workspace_path"] for i in ids} == {str(tmp_path)}
    assert [db.get_dependencies(i) for i in ids] == [[], ["p__a"], ["p__b"]]
    db.create_task("q", "no project")                           # these may run side by side
    ids = _split(db, "q", [SubTaskSpec(sub_id=i, description=i) for i in ("a", "b")])
    assert [db.get_dependencies(i) for i in ids] == [[], []]
    assert db.get_dependencies("q") == ids


def test_sub_tasks_listed_out_of_order_or_in_a_circle_are_all_created(db):  # noqa: F811
    db.create_task("p", "x")
    db.create_task("q", "x")
    _split(db, "p", [SubTaskSpec(sub_id="cli", description="c", depends_on=["core"]),
                     SubTaskSpec(sub_id="core", description="d")])
    assert db.get_dependencies("p__cli") == ["p__core"]
    _split(db, "q", [SubTaskSpec(sub_id="a", description="a", depends_on=["b"]),
                     SubTaskSpec(sub_id="b", description="b", depends_on=["a"])])
    assert db.get_dependencies("q__a") == [] and db.get_dependencies("q__b") == ["q__a"]


def test_a_split_task_joins_its_parts_and_answers_for_all_their_work(team, monkeypatch):
    team.db.create_task("job", "all of it")
    _split(team.db, "job", [SubTaskSpec(sub_id=i, description=i) for i in ("a", "b")])
    team("job__a", {"a.py": "a\n"})
    team("job__b", {"b.py": "b\n"})
    assert team("job", {}).success                              # nothing left to change
    assert "already built" in team.seen[-1]["handoff_note"]
    start = team.db.get_task("job")["original_commit"]
    assert _git(team.root / "job", "diff", "--name-only", start).split() == ["a.py", "b.py"]


def test_a_retry_in_the_project_keeps_what_the_parts_built(team, tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    gm.ensure_workspace_repo(str(repo))
    first = _git(repo, "rev-parse", "HEAD")
    team.db.create_task("job", "all of it", workspace_path=str(repo))
    _split(team.db, "job", [SubTaskSpec(sub_id=i, description=i) for i in ("a", "b")])
    team("job__a", {"a.py": "a\n"})
    team("job__b", {"b.py": "b\n"})
    assert team("job", {"join.py": "broken\n"}).success
    assert team.db.get_task("job")["original_commit"] == first
    Orchestrator._wipe_workspace(SimpleNamespace(db=team.db), "job")
    assert (repo / "a.py").exists() and (repo / "b.py").exists()
    assert not (repo / "join.py").exists()
