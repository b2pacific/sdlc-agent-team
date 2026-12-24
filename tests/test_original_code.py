"""Failures that were there before the task don't count against it.

Real git, sandbox and pytest; only the model is faked.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

import config
from agents.qa.agent import QAAgent, settle_old_failures
from utils import original_code, sandbox
from utils.original_code import names_failure
from utils.workspace_tools import WorkspaceToolRunner

PYTEST = f'"{sys.executable}" -m pytest -q -p no:cacheprovider'


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A repo with one failing and one passing test; the task then breaks the second."""
    monkeypatch.setattr(config, "WORKSPACE_DIR", str(tmp_path / "workspace"))
    root = tmp_path / "workspace" / "t1"
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("def one():\n    return 1\n")
    (root / "test_app.py").write_text(
        "from app import one\n\ndef test_old():\n    assert one() == 5\n\n"
        "def test_good():\n    assert one() == 1\n")
    (root / ".gitignore").write_text("local.txt\n__pycache__/\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    (root / "local.txt").write_text("ignored")
    (root / "app.py").write_text("def one():\n    return 2\n")
    (root / "new.py").write_text("")
    yield root
    sandbox.remove_state(str(root))


def runner_for(ws):
    return WorkspaceToolRunner(str(ws), original_commit=git(ws, "rev-parse", "HEAD"))


def test_runs_the_old_code_and_leaves_the_workspace_alone(ws):
    before = git(ws, "status", "--porcelain"), (ws / "app.py").read_text()
    r = runner_for(ws).execute("run_on_original_code", {
        "command": f"{PYTEST} {ws}/test_app.py; ls; echo x > app.py; echo y > made.txt"})
    assert "1 failed, 1 passed" in r["stdout"]
    assert "local.txt" in r["stdout"] and "new.py" not in r["stdout"]
    assert (git(ws, "status", "--porcelain"), (ws / "app.py").read_text()) == before
    state = sandbox.state_dir(str(ws))
    assert not [n for n in os.listdir(state) if n.startswith("original-")]


def test_a_package_linked_to_the_workspace_loads_the_old_code(ws):
    site = os.path.join(sandbox.state_dir(str(ws)), "pyuser", "lib", "site-packages")
    os.makedirs(site)
    with open(os.path.join(site, "app.pth"), "w") as f:
        f.write(os.path.realpath(ws))
    r = runner_for(ws).execute("run_on_original_code", {
        "command": f'cd / && "{sys.executable}" -c "import app; print(app.one())"'})
    assert r["stdout"].strip() == "1", r


def test_the_tool_is_offered_only_for_a_change_to_existing_code(ws, tmp_path):
    def offered(path, commit):
        r = WorkspaceToolRunner(str(path), original_commit=commit)
        return "run_on_original_code" in {d["function"]["name"] for d in r.definitions}
    assert offered(ws, git(ws, "rev-parse", "HEAD"))
    assert not offered(ws, None)
    new = tmp_path / "workspace" / "new"
    new.mkdir()
    git(new, "init", "-q")
    (new / ".gitignore").write_text("x")
    git(new, "add", "-A")
    git(new, "commit", "-qm", "baseline")
    assert not offered(new, git(new, "rev-parse", "HEAD"))
    assert "error" in WorkspaceToolRunner(str(ws)).execute("run_on_original_code", {"command": "ls"})


def test_dangerous_commands_are_refused_there_too(ws):
    r = runner_for(ws).execute("run_on_original_code", {"command": "sudo ls"})
    assert "error" in r and "stdout" not in r


@pytest.mark.parametrize("output,test,expected", [
    ("FAILED tests/test_a.py::test_x - assert 1 == 2", "tests/test_a.py::test_x", True),
    ("FAILED tests/test_a.py::test_x - assert 1 == 2", "tests/test_b.py::test_x", False),
    ("FAILED tests/test_a.py::test_x_more - boom", "tests/test_a.py::test_x", False),
    ("tests/test_a.py::test_x PASSED", "tests/test_a.py::test_x", False),
    ("ERROR: not found: /w/tests/test_a.py::test_x", "tests/test_a.py::test_x", False),
    ("ERROR: test_x (unittest.loader._FailedTest.test_x)", "test_x", False),
    ("FAIL: test_x (check_a.T.test_x)", "check_a.T.test_x", True),
    ("--- FAIL: TestAdd (0.00s)", "TestAdd", True),
    ("  ✕ adds numbers (3 ms)", "adds numbers", True),
    ("  ✓ adds numbers (3 ms)", "adds numbers", False),
])
def test_reading_a_failure_from_runner_output(output, test, expected):
    assert names_failure(output, test) is expected


def qa(ws, monkeypatch, reported, original=PYTEST, description="change one()", **kwargs):
    import agents.qa.agent as qa_agent
    offered = []

    def loop(task, cases, analysis, workspace, runner, **_):
        offered.append("run_on_original_code" in {d["function"]["name"] for d in runner.definitions})
        runner.execute("run_on_original_code", {"command": original})
        return {"overall_status": "failed", "summary": f"{len(reported)} failed", "command": PYTEST,
                "results": [{"test_id": t, "status": "failed", "failure_cause": c}
                            for t, c in reported]}
    monkeypatch.setattr(qa_agent, "run_qa_loop", loop)
    task = {"task_id": "t1", "description": description, "workspace_path": str(ws),
            "original_commit": git(ws, "rev-parse", "HEAD")}
    return QAAgent().run(task, [], **kwargs), offered[0]


@pytest.mark.parametrize("command", [PYTEST, PYTEST + " | cat"])      # a pipe hides the exit code
def test_an_old_failure_does_not_fail_the_task(ws, monkeypatch, command):
    result, _ = qa(ws, monkeypatch, [("test_app.py::test_old", "pre_existing")], original=command)
    assert result.overall_status == "passed"
    assert "already failed before this task: test_app.py::test_old" in result.summary
    assert result.results[0]["status"] == "skipped"


def test_a_new_failure_still_does_and_a_false_claim_is_not_accepted(ws, monkeypatch):
    from agents.qa.agent import format_qa_feedback
    result, _ = qa(ws, monkeypatch, [("test_app.py::test_old", "pre_existing"),
                                     ("test_app.py::test_good", "pre_existing")])
    assert result.overall_status == "failed"
    feedback = format_qa_feedback(result)
    assert "FAILED: test_app.py::test_good" in feedback
    assert "FAILED: test_app.py::test_old" not in feedback


def test_a_claim_without_a_run_on_the_old_code_is_not_accepted(ws, monkeypatch):
    result, _ = qa(ws, monkeypatch, [("test_app.py::test_old", "pre_existing")], original="ls")
    assert result.overall_status == "failed"


def test_a_test_the_task_names_is_never_excused(ws, monkeypatch):
    result, _ = qa(ws, monkeypatch, [("test_app.py::test_old", "pre_existing")],
                   description="Make test_old pass")
    assert result.overall_status == "failed"


def test_testing_existing_code_reports_old_failures(ws, monkeypatch):
    result, offered = qa(ws, monkeypatch, [("C1", "pre_existing")],
                         test_cases=[{"case_id": "C1", "scenario": "s"}])
    assert not offered and result.overall_status == "failed"


def test_other_verdicts_are_left_alone():
    assert settle_old_failures("passed", "ok", [], ["FAILED x"], "") == ("passed", "ok")
