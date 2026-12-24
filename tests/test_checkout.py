"""Tasks on the user's repository work in their own clone (utils/checkout.py).

Real git, the real executor, coding agent and sandbox; only the model is faked.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading

import pytest

import config
from db.manager import DatabaseManager
from db.schema import initialize_db
from tests.integration.conftest import wired_executor
from tests.integration.test_e2e_self_reliability import ScriptedAgent, _passing_agents
from utils import checkout
from utils.result_types import CodingResult, VerificationResult


def git(cwd, *args, check=True):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          cwd=cwd, capture_output=True, text=True, check=check).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    import agents.coding.agent as ca
    import orchestrator.pipeline_executor as pe
    import utils.workspace as uw
    for mod in (config, pe, uw, ca):
        monkeypatch.setattr(mod, "WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(config, "ISOLATED_CHECKOUTS", True)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    git(repo, "remote", "add", "origin", "git@github.com:acme/widgets.git")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    initialize_db(str(tmp_path / "t.db"))
    db = DatabaseManager(str(tmp_path / "t.db"))

    class Env:
        pass
    e = Env()
    e.repo, e.db, e.tmp, e.patch = repo, db, tmp_path, monkeypatch
    e.output = lambda tid: json.loads((tmp_path / "out" / f"{tid}.json").read_text())
    return e


def coder(env, write):
    """The real CodingAgent; *write(task, workspace)* stands in for the model."""
    import agents.coding.agent as ca

    def loop(task, workspace_path, **_):
        write(task, workspace_path)
        return {"success": True, "summary": "ok", "commit_message": f"feat: {task['task_id']}"}
    env.patch.setattr(ca, "run_coding_loop", loop)
    return ca.CodingAgent(env.db)


def run(env, tid, agent, pipeline="build_and_test", **agents):
    wired_executor(pipeline, env.db, {**_passing_agents(), "coding": agent, **agents}).execute(tid)
    return env.db.get_task(tid)


def add_file(task, ws):
    with open(os.path.join(ws, f"{task['task_id']}.py"), "w") as f:
        f.write("y = 2\n")


def state(repo):
    return (git(repo, "rev-parse", "--abbrev-ref", "HEAD"), git(repo, "rev-parse", "HEAD"),
            git(repo, "status", "--porcelain"), git(repo, "stash", "list"),
            (repo / "app.py").read_text())


def test_result_is_a_branch_and_the_users_checkout_is_untouched(env):
    (env.repo / "app.py").write_text("x = 1\nwip = True\n")
    (env.repo / "notes.txt").write_text("mine")
    before = state(env.repo)
    env.db.create_task("t1", "add a thing", workspace_path=str(env.repo))
    task = run(env, "t1", coder(env, add_file))
    assert task["status"] == "qa_passed"
    assert state(env.repo) == before
    assert git(env.repo, "show", "--name-only", "--format=%s", "feature/t1").split() == [
        "feat:", "t1", "t1.py"]
    out = env.output("t1")["checkout"]
    assert out["published"] and out["branch"] == "feature/t1"
    assert "Uncommitted changes" in out["notes"][0]


def test_two_tasks_at_once_do_not_see_each_other(env):
    both, seen = threading.Barrier(2, timeout=60), {}

    def write(task, ws):
        add_file(task, ws)
        both.wait()                 # both are half done at the same moment
        seen[task["task_id"]] = sorted(f for f in os.listdir(ws) if f.endswith(".py"))
    agent = coder(env, write)
    for t in ("a1", "b1"):
        env.db.create_task(t, "add a thing", workspace_path=str(env.repo))
    threads = [threading.Thread(target=run, args=(env, t, agent)) for t in ("a1", "b1")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert seen == {"a1": ["a1.py", "app.py"], "b1": ["app.py", "b1.py"]}
    for t in ("a1", "b1"):
        assert env.db.get_task(t)["status"] == "qa_passed"
        assert git(env.repo, "diff", "--name-only", "main", f"feature/{t}") == f"{t}.py"


def test_dependent_task_starts_from_the_work_it_depends_on(env):
    agent = coder(env, add_file)
    for t in ("a1", "b1"):
        env.db.create_task(t, "add a thing", workspace_path=str(env.repo))
        run(env, t, agent)
    env.db.create_task("c1", "add more", workspace_path=str(env.repo), depends_on=["a1", "b1"])
    task = run(env, "c1", agent)
    files = git(env.repo, "ls-tree", "--name-only", "feature/c1").split()
    assert files == ["a1.py", "app.py", "b1.py", "c1.py"]
    # Only this task's own work counts as its change.
    assert git(env.repo, "diff", "--name-only", task["original_commit"], "feature/c1") == "c1.py"


def test_conflicting_dependencies_ask_a_human_and_leave_nothing_behind(env):
    def write(task, ws):
        with open(os.path.join(ws, "app.py"), "w") as f:
            f.write(task["task_id"])
    agent = coder(env, write)
    for t in ("a1", "b1"):
        env.db.create_task(t, "change it", workspace_path=str(env.repo))
        run(env, t, agent)
    env.db.create_task("c1", "more", workspace_path=str(env.repo), depends_on=["a1", "b1"])
    import utils.escalation as esc
    asked = {}
    env.patch.setattr(esc, "resolve_or_escalate",
                      lambda tid, agent, err, *a, **k: asked.update(err=err, **k) or ("parked", 1))
    before = state(env.repo)
    run(env, "c1", agent)
    assert "Conflicts: app.py" in asked["err"] and asked["human_only"]
    assert state(env.repo) == before
    assert not (env.tmp / "workspace" / "_checkouts" / "c1").exists()


def test_rejected_work_stays_in_the_same_checkout_and_is_published_once_fixed(env):
    paths = []

    def write(task, ws):
        paths.append(ws)
        with open(os.path.join(ws, "n.py"), "a") as f:
            f.write("z = 1\n")
    env.db.create_task("t1", "fix it", workspace_path=str(env.repo))
    verifier = ScriptedAgent(VerificationResult(verdict="unmet", unmet_criteria=["c"]),
                             VerificationResult(verdict="verified"))
    run(env, "t1", coder(env, write), verifier=verifier)
    assert len(paths) == 2 and paths[0] == paths[1] != str(env.repo)
    assert git(env.repo, "show", "fix/t1:n.py") == "z = 1\nz = 1"


def prepared(env, tid="t1", **kw):
    env.db.create_task(tid, "fix it", workspace_path=str(env.repo), **kw)
    checkout.prepare(env.db.get_task(tid), env.db)
    return env.db.get_task(tid)


def commit(ws, name):
    with open(os.path.join(ws, name), "w") as f:
        f.write(name)
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", name)


def test_publish_follows_rewritten_history_but_never_overwrites_the_users_commits(env):
    task = prepared(env)
    ws, branch = task["workspace_path"], task["agent_branch"]
    commit(ws, "one")
    assert checkout.publish("t1", env.db)["published"]
    git(ws, "reset", "-q", "--hard", task["original_commit"])   # what a coding retry does
    commit(ws, "two")
    assert checkout.publish("t1", env.db)["published"]
    assert git(env.repo, "log", "-1", "--format=%s", branch) == "two"

    git(env.repo, "checkout", "-q", branch)
    commit(env.repo, "mine")
    commit(ws, "three")
    report = checkout.publish("t1", env.db)
    assert not report["published"] and "changed by someone else" in report["notes"][-1]
    assert git(env.repo, "log", "-1", "--format=%s", branch) == "mine"


def test_publish_does_not_move_a_branch_the_user_has_checked_out(env):
    task = prepared(env)
    commit(task["workspace_path"], "one")
    checkout.publish("t1", env.db)
    git(env.repo, "checkout", "-q", task["agent_branch"])
    commit(task["workspace_path"], "two")
    assert not checkout.publish("t1", env.db)["published"]
    assert git(env.repo, "status", "--porcelain") == ""


def test_nothing_committed_adds_no_branch(env):
    task = prepared(env)
    assert not checkout.publish("t1", env.db)["published"]
    assert git(env.repo, "branch", "--list", task["agent_branch"]) == ""


def test_clone_has_the_remotes_and_branches_but_shares_no_files(env):
    git(env.repo, "branch", "other")
    ws = prepared(env)["workspace_path"]
    assert git(ws, "remote", "-v").split()[:2] == ["origin", "git@github.com:acme/widgets.git"]
    assert git(ws, "rev-parse", "origin/main") == git(env.repo, "rev-parse", "main")
    assert git(ws, "rev-parse", "other")
    assert not os.path.exists(os.path.join(ws, ".git", "objects", "info", "alternates"))
    shared = [f for d, _, fs in os.walk(os.path.join(ws, ".git", "objects")) for f in fs
              if os.stat(os.path.join(d, f)).st_nlink > 1]
    assert shared == []


def test_taken_branch_name_gets_a_suffix(env):
    git(env.repo, "branch", "fix/t1")
    assert prepared(env)["agent_branch"] == "fix/t1-2"


def test_leftover_checkout_is_kept_aside(env):
    old = env.tmp / "workspace" / "_checkouts" / "t1"
    old.mkdir(parents=True)
    (old / "work.py").write_text("keep")
    prepared(env)
    assert (old.parent / "t1.old1" / "work.py").read_text() == "keep"


@pytest.mark.parametrize("source_kind", ["shallow", "detached", "subfolder"])
def test_unusual_repositories(env, source_kind):
    commit(env.repo, "two")
    path = env.repo
    if source_kind == "shallow":
        path = env.tmp / "shallow"
        git(env.tmp, "clone", "-q", "--depth", "1", f"file://{env.repo}", str(path))
    elif source_kind == "detached":
        git(env.repo, "checkout", "-q", "--detach", "HEAD~1")
    else:
        path = env.repo / "sub"
        path.mkdir()
    env.db.create_task("t1", "fix it", workspace_path=str(path))
    task = run(env, "t1", coder(env, add_file))
    assert task["status"] == "qa_passed"
    top = path if source_kind == "shallow" else env.repo
    assert "t1.py" in git(top, "ls-tree", "--name-only", "fix/t1").split()


def test_when_a_checkout_is_needed(env):
    task = {"task_id": "t", "workspace_path": str(env.repo)}
    code = ["coding", "qa", "verifier"]
    assert checkout.needed(task, code, env.db)
    assert not checkout.needed(task, ["reviewer"], env.db)                      # only reads
    assert not checkout.needed({"task_id": "t"}, code, env.db)                  # own empty folder
    assert not checkout.needed({**task, "agent_branch": "fix/t"}, code, env.db)  # already started in place
    env.patch.setattr(config, "ISOLATED_CHECKOUTS", False)
    assert not checkout.needed(task, code, env.db)


def test_folder_without_git_is_used_in_place(env):
    plain = env.tmp / "plain"
    plain.mkdir()
    env.db.create_task("t1", "fix it", workspace_path=str(plain))
    task = run(env, "t1", ScriptedAgent(CodingResult(success=True)))
    assert task["workspace_path"] == str(plain) and "checkout" not in env.output("t1")


def test_agents_are_pointed_at_the_clone_not_the_users_path(env):
    r = str(env.repo)
    seen = {}
    env.db.create_task("t1", f"fix {r}/app.py in {r}. Not {r}-old, {r}.git", workspace_path=r)
    ws_task = run(env, "t1", coder(env, lambda t, ws: seen.update(d=t["description"], ws=ws)))
    ws = seen["ws"]
    assert seen["d"] == f"fix {ws}/app.py in {ws}. Not {r}-old, {r}.git"
    assert r + "/app.py" in ws_task["description"]                      # stored text unchanged


def test_agent_commands_cannot_touch_the_users_repository(env):
    from utils import sandbox
    if not sandbox.status().active:
        pytest.skip("no sandbox on this system")
    # pytest's folders are under the temp dir, which agents may write to.
    home_repo = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "utils"))
    ws = prepared(env)["workspace_path"]
    r = sandbox.run(f"touch '{home_repo}/should_not_exist'", cwd=ws, timeout=30)
    assert r.returncode != 0 and not os.path.exists(f"{home_repo}/should_not_exist")
    r = sandbox.run("echo 1 > new && git add -A && git commit -qm ok && git log -1 --format=%s",
                    cwd=ws, timeout=30)
    assert r.stdout.strip() == "ok", r.stderr


def test_each_checkout_is_its_own_sandbox_workspace(env):
    from utils.sandbox import _workspace_root
    root = os.path.realpath(config.WORKSPACE_DIR)
    assert _workspace_root(f"{root}/_checkouts/t1/src") == f"{root}/_checkouts/t1"


def test_a_split_task_checks_all_its_parts_and_a_retry_keeps_them(env):
    """Parts work in clones of the user's repository; the task they came from joins them."""
    from agents.coding.git_manager import stash_and_reset
    env.db.create_task("p", "big change", workspace_path=str(env.repo))
    for n, deps in (("1", []), ("2", ["p__1"])):
        env.db.create_task(f"p__{n}", "part", deps, workspace_path=str(env.repo),
                           metadata={"parent_task_id": "p", "root_task_id": "p"})
        run(env, f"p__{n}", coder(env, add_file), pipeline="plan_and_build")
    env.db.add_dependencies("p", ["p__1", "p__2"])
    notes = []

    def join(task, ws):
        notes.append(task.get("handoff_note", ""))
        assert {"p__1.py", "p__2.py"} <= set(os.listdir(ws))
        add_file(task, ws)
    before = state(env.repo)
    task = run(env, "p", coder(env, join))
    assert task["status"] == "qa_passed" and "parts are already built" in notes[0]
    ws = task["workspace_path"]
    changed = git(ws, "diff", "--name-only", task["original_commit"], "HEAD").split()
    assert changed == ["p.py", "p__1.py", "p__2.py"]        # what QA and the verifier look at
    assert git(env.repo, "diff", "--name-only", "main", task["agent_branch"]).split() == changed
    assert state(env.repo) == before
    stash_and_reset(ws, env.db.get_task_metadata("p")["start_commit"], 1)
    assert sorted(f for f in os.listdir(ws) if f.endswith(".py")) == ["app.py", "p__1.py", "p__2.py"]


def test_a_task_is_split_before_it_gets_a_clone(env, monkeypatch):
    """Otherwise its parts would inherit the clone instead of the user's repository."""
    import orchestrator.router as router
    from utils.result_types import DecompositionResult, PipelineStage
    code = router.PIPELINE_TEMPLATES["build_and_test"]
    monkeypatch.setitem(router.PIPELINE_TEMPLATES, "decompose", code.model_copy(update={
        "pipeline_type": "decompose", "stages": [PipelineStage(agent="decomposer"), *code.stages]}))
    env.db.create_task("p", "big change", workspace_path=str(env.repo))
    seen = {}

    class Splitter:
        def run(self, task, **_):
            seen["at"] = task["workspace_path"]
            return DecompositionResult(needs_build=True, spawned_task_ids=["p__1"])
    task = run(env, "p", None, pipeline="decompose", decomposer=Splitter())
    assert seen["at"] == str(env.repo) == task["workspace_path"]
    assert (task["status"], task["resume_from"]) == ("pending", "coding")


def test_follow_up_without_a_path_continues_in_the_repo_of_its_dependency(env):
    agent = coder(env, add_file)
    env.db.create_task("t1", "add a thing", workspace_path=str(env.repo))
    run(env, "t1", agent)
    env.db.create_task("r1", "research")            # no code, so it doesn't matter here
    env.db.create_task("t2", "add more", depends_on=["r1", "t1"])
    before = state(env.repo)
    task = run(env, "t2", agent)
    assert git(env.repo, "ls-tree", "--name-only", "feature/t2").split() == ["app.py", "t1.py", "t2.py"]
    assert git(env.repo, "diff", "--name-only", task["original_commit"], "feature/t2") == "t2.py"
    assert state(env.repo) == before


@pytest.mark.parametrize("case", ["two repos", "code of its own", "explicitly none", "already started"])
def test_follow_up_does_not_guess_a_repo(env, case):
    env.db.create_task("t1", "a", workspace_path=str(env.repo))
    env.db.create_task("t2", "b", workspace_path=str(env.tmp) if case == "two repos" else None)
    if case == "code of its own":
        (env.tmp / "workspace" / "t2" / ".git").mkdir(parents=True)
    path = "" if case == "explicitly none" else None
    env.db.create_task("t3", "c", depends_on=["t1", "t2"], workspace_path=path)
    if case == "already started":
        env.db.update_task_fields("t3", original_commit="abc")
    task = env.db.get_task("t3")
    assert checkout.follow(task, ["coding"], env.db) == task
    assert env.db.get_task("t3")["workspace_path"] == path


@pytest.mark.parametrize("named", [True, False])
def test_review_of_an_earlier_task_sees_exactly_its_work(env, named):
    import agents.reviewer.agent as ra
    env.db.create_task("t1", "add a thing", workspace_path=str(env.repo))
    run(env, "t1", coder(env, add_file))
    before = state(env.repo), git(env.repo, "branch")
    env.db.create_task("t2", "review it", depends_on=["t1"],
                       workspace_path=str(env.repo) if named else None)
    seen = {}

    def review(task, plan, files):
        seen.update(files=files, text=task["description"])
        return {"verdict": "approved", "summary": "ok", "findings": []}
    env.patch.setattr(ra, "generate_review", review)
    task = run(env, "t2", None, pipeline="review_only", reviewer=ra.ReviewerAgent())
    assert task["status"] == "completed", task["last_error"]
    assert list(seen["files"]) == ["t1.py"]
    assert f"git diff {git(env.repo, 'rev-parse', 'main')} HEAD" in seen["text"]
    assert (state(env.repo), git(env.repo, "branch")) == before
    assert env.output("t2")["checkout"]["published"] is False


def test_review_without_earlier_tasks_still_reads_the_users_checkout(env):
    env.db.create_task("t1", "review it", workspace_path=str(env.repo))
    assert run(env, "t1", None, pipeline="review_only")["workspace_path"] == str(env.repo)
