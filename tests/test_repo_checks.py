"""The repository's own linters and type checkers (utils/repo_checks.py).

Real git, sandbox, gofmt and npm; "ruff" is a small stand-in in the repository, so that
nothing is downloaded. The model is scripted."""
from __future__ import annotations

import os
import shutil

import pytest

import config
from tests.test_checkout import coder, env, git, run  # noqa: F401
from utils import repo_checks, sandbox

# `python3 -m ruff` finds this file in the folder it runs in.
RUFF = '''
import sys
args = [a for a in sys.argv[1:] if not a.startswith("--")]
if "--version" in sys.argv: sys.exit(0)
mode, files, bad = args[0], args[1:], 0
for f in files:
    lines = open(f).read().split("\\n")
    if mode == "format":
        if any(l != l.rstrip() for l in lines):
            if "--check" in sys.argv:
                print("Would reformat:", f); bad = 1
            else:
                open(f, "w").write("\\n".join(l.rstrip() for l in lines))
    else:
        for n, l in enumerate(lines, 1):
            if "BAD" in l: print(f"{f}:{n}:1: X1 {l.strip()}"); bad += 1
if bad and mode == "check": print(f"Found {bad} error{'s' * (bad > 1)}.")
sys.exit(1 if bad else 0)
'''


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_DIR", str(tmp_path / "workspace"))
    root = tmp_path / "workspace" / "t1"
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    yield root
    sandbox.remove_state(str(root))


def write(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def base(root, files):
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return {"task_id": "t1", "original_commit": git(root, "rev-parse", "HEAD")}


PY = {"ruff.py": RUFF, "ruff.toml": "", ".gitignore": "__pycache__/\n"}


def test_only_new_problems_in_changed_files_count(ws):
    task = base(ws, {**PY, "a.py": "x = 1\nBAD old\n", "other.py": "BAD other\n"})
    write(ws, {"a.py": "x = 1\ny = 2\n\nBAD old\nBAD new\n"})
    r = repo_checks.check(task, str(ws))
    assert r.problems == {"ruff check": "a.py:5:1: X1 BAD new"} and r.ran == ["ruff check"]


def test_fewer_old_problems_is_not_a_new_one(ws):
    task = base(ws, {**PY, "a.py": "BAD one\nBAD two\n"})
    write(ws, {"a.py": "x = 1\nBAD two\n"})
    assert repo_checks.check(task, str(ws)).problems == {}


def test_a_second_copy_of_an_old_problem_counts(ws):
    task = base(ws, {**PY, "a.py": "BAD one\n"})
    write(ws, {"a.py": "BAD one\nBAD one\n"})
    assert "a.py:2" in repo_checks.check(task, str(ws)).problems["ruff check"]


def test_formatting_is_repaired_but_not_in_files_that_were_messy_before(ws):
    task = base(ws, {**PY, "ruff.toml": "", ".pre-commit-config.yaml": "- id: ruff-format\n",
                     "neat.py": "a = 1\n", "messy.py": "a = 1  \n"})
    write(ws, {"neat.py": "a = 2  \n", "messy.py": "a = 1  \nb = 1  \n", "new.py": "c = 1  \n"})
    r = repo_checks.check(task, str(ws))
    assert r.problems == {} and "ruff format" in r.ran
    assert [(ws / f).read_text() for f in ("neat.py", "messy.py", "new.py")] == [
        "a = 2\n", "a = 1  \nb = 1  \n", "c = 1\n"]


def test_a_repository_without_checks_runs_nothing(ws):
    task = base(ws, {"a.py": "x = 1\n"})
    write(ws, {"a.py": "BAD\n"})
    r = repo_checks.check(task, str(ws))
    assert (r.ran, r.skipped, r.summary()) == ([], [], "")


def test_turned_off(ws, monkeypatch):
    monkeypatch.setattr(config, "REPO_CHECKS", False)
    task = base(ws, {**PY})
    write(ws, {"a.py": "BAD\n"})
    assert repo_checks.check(task, str(ws)).ran == []


def test_a_tool_that_breaks_is_reported_and_not_blamed_on_the_code(ws):
    task = base(ws, {**PY, "a.py": "", "ruff.py":
                     "import sys\nif '--version' not in sys.argv: print('boom'); sys.exit(2)\n"})
    write(ws, {"a.py": "x = 2\n"})
    r = repo_checks.check(task, str(ws))
    assert r.skipped == ["ruff check could not run (boom)"] and r.ran == []


def test_a_slow_check_is_skipped(ws, monkeypatch):
    monkeypatch.setattr(config, "REPO_CHECK_TIMEOUT_SEC", 1)
    task = base(ws, {**PY, "ruff.py": "import sys, time\nif '--version' not in sys.argv: time.sleep(9)\n"})
    write(ws, {"a.py": "x = 1\n"})
    assert repo_checks.check(task, str(ws)).skipped == ["ruff check took too long"]


@pytest.mark.skipif(not shutil.which("gofmt"), reason="needs gofmt")
def test_go_formatting(ws):
    task = base(ws, {"svc/go.mod": "module x\n", "svc/a.go": "package x\n"})
    write(ws, {"svc/a.go": "package x\n\nfunc  F()  {}\n", "svc/vendor/b.go": "package  b\n"})
    r = repo_checks.check(task, str(ws))
    assert r.problems == {} and "gofmt" in r.ran
    assert (ws / "svc/a.go").read_text() == "package x\n\nfunc F() {}\n"
    assert (ws / "svc/vendor/b.go").read_text() == "package  b\n"


@pytest.mark.skipif(not shutil.which("npm"), reason="needs npm")
def test_npm_scripts_run_on_a_copy(ws):
    script = ("const fs=require('fs');const t=fs.readFileSync('a.ts','utf8');fs.writeFileSync('a.ts','rewritten');"
              "console.log('a.ts');t.split('\\n').forEach((l,i)=>{if(l.includes('any'))console.log(`  ${i+1}:3  error  ${l}`)});"
              "process.exit(t.includes('any')?1:0)")
    task = base(ws, {".gitignore": "node_modules/\n", "web/lint.js": script, "web/a.ts": "old any\n",
                     "web/package.json": '{"scripts": {"lint": "node lint.js", "build": "x"}}'})
    write(ws, {"web/a.ts": "fine\nold any\nnew any\n"})
    r = repo_checks.check(task, str(ws))
    assert r.skipped == ["lint in web: its packages are not installed"] and not r.ran
    (ws / "node_modules").mkdir()
    r = repo_checks.check(task, str(ws))
    assert r.skipped == []
    assert r.problems == {"npm run lint in web": "a.ts\n  3:3  error  new any"}
    assert (ws / "web/a.ts").read_text() == "fine\nold any\nnew any\n"


def test_versions_come_from_the_repository(ws):
    base(ws, {"uv.lock": '[[package]]\nname = "ruff"\nversion = "0.4.2"\n',
              "requirements-dev.txt": "types-mypy==9\nmypy==1.8.0\n",
              ".pre-commit-config.yaml": "- repo: https://github.com/psf/black\n  rev: 24.1.0\n"})
    f = repo_checks._Finder(str(ws), [])
    assert [f._pinned(t) for t in ("ruff", "mypy", "black", "flake8")] == ["0.4.2", "1.8.0", "24.1.0", ""]


# ---- the coding agent -------------------------------------------------------------------

@pytest.fixture
def linted(env):  # noqa: F811
    write(env.repo, PY)
    git(env.repo, "add", "-A")
    git(env.repo, "commit", "-qm", "add ruff")
    env.db.create_task("t1", "add a thing", workspace_path=str(env.repo))
    env.calls = []

    def go(*steps):
        def loop(task, folder):
            env.calls.append(task.get("handoff_note") or "")
            steps[min(len(env.calls), len(steps)) - 1](folder)
        return run(env, "t1", coder(env, loop))
    env.go = go
    return env


def put(text, name="new.py"):
    def step(folder):
        with open(os.path.join(folder, name), "w") as f:
            f.write(text)
    return step


def commits(env):  # noqa: F811
    task = env.db.get_task("t1")
    return git(task["workspace_path"], "log", "--format=%s", f"{task['original_commit']}..HEAD").split("\n")


def test_new_problems_go_back_to_the_model_and_end_in_one_commit(linted):
    task = linted.go(put("BAD\n"), put("good = 1\n"))
    assert task["status"] == "qa_passed" and task["retry_count"] == 0
    assert len(linted.calls) == 2 and "new.py:1:1: X1 BAD" in linted.calls[1]
    assert git(task["workspace_path"], "show", "HEAD:new.py") == "good = 1" and len(commits(linted)) == 1
    assert linted.db.get_task_metadata("t1")["repo_checks"] == "no new problems from ruff check"


def test_problems_that_stay_are_reported_and_do_not_fail_the_task(linted):
    task = linted.go(put("BAD\n"))
    assert task["status"] == "qa_passed" and len(linted.calls) == 2      # no progress: no third try
    assert "new problems left** from ruff check" in linted.db.get_task_metadata("t1")["repo_checks"]
    assert any("still report new problems" in w for w in linted.output("t1")["pipeline_warnings"])


def test_a_fix_that_breaks_the_build_is_thrown_away(linted, monkeypatch):
    import utils.build_check as bc
    monkeypatch.setattr(bc, "run_build_check", lambda ws, *a, **k: (
        "broken" not in open(os.path.join(ws, "new.py")).read(), ""))
    task = linted.go(put("BAD\n"), put("broken\n"))
    assert task["status"] == "qa_passed"
    assert git(task["workspace_path"], "show", "HEAD:new.py") == "BAD"


def test_a_crash_while_fixing_keeps_the_work(linted):
    def crash(folder):
        put("half")(folder)
        raise RuntimeError("model died")
    task = linted.go(put("BAD\n"), crash)
    assert task["status"] == "qa_passed"
    assert git(task["workspace_path"], "show", "HEAD:new.py") == "BAD"


def test_the_pull_request_names_the_checks():
    from agents.delivery.agent import DeliveryAgent
    body = DeliveryAgent(None)._pr_body(
        {"task_id": "t", "description": "x", "metadata_json": {"repo_checks": "no new problems from mypy"}},
        os.getcwd(), {"overall_status": "passed", "summary": "ok"}, None)
    assert "- The repository's own checks: no new problems from mypy" in body
