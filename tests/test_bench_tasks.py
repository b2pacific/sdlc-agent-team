"""The head-to-head benchmark must itself be trustworthy.

For every task in eval/bench/tasks:
- its hidden acceptance tests PASS against the reference solution (a wrong
  hidden test would unfairly fail both systems), and
- they FAIL against the untouched starting point (the task isn't pre-solved).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TASKS = os.path.join(ROOT, "eval", "bench", "tasks")
TASK_IDS = sorted(d for d in os.listdir(TASKS) if os.path.isdir(os.path.join(TASKS, d)))


def _workspace(tmp_path, task_id, with_reference: bool):
    ws = tmp_path / "ws"
    seed = os.path.join(TASKS, task_id, "seed")
    if os.path.isdir(seed):
        shutil.copytree(seed, ws)
    else:
        ws.mkdir()
    if with_reference:
        shutil.copytree(os.path.join(TASKS, task_id, "reference"), ws, dirs_exist_ok=True)
    return ws


def _run_hidden(ws, task_id):
    from eval.bench_vs_claude_code import run_hidden_tests
    return run_hidden_tests(str(ws), os.path.join(TASKS, task_id, "hidden"),
                            python=sys.executable, sandboxed=False)


def test_tasks_present():
    assert len(TASK_IDS) >= 9
    for t in TASK_IDS:
        spec = json.load(open(os.path.join(TASKS, t, "task.json")))
        assert spec["id"] == t and spec["description"] and spec["difficulty"]
        assert os.listdir(os.path.join(TASKS, t, "hidden"))


@pytest.mark.parametrize("task_id", TASK_IDS)
def test_hidden_tests_pass_on_reference(tmp_path, task_id):
    r = _run_hidden(_workspace(tmp_path, task_id, with_reference=True), task_id)
    assert r["total"] > 0 and r["failed"] == 0 and r["passed"] == r["total"], r


@pytest.mark.parametrize("task_id", TASK_IDS)
def test_hidden_tests_fail_on_starting_point(tmp_path, task_id):
    r = _run_hidden(_workspace(tmp_path, task_id, with_reference=False), task_id)
    assert r["passed"] < r["total"] or r["total"] == 0 or r["error"], r


SEEDS_WITH_TESTS = [t for t in TASK_IDS if os.path.isdir(os.path.join(TASKS, t, "seed", "tests"))]


@pytest.mark.parametrize("with_reference", [False, True])
@pytest.mark.parametrize("task_id", SEEDS_WITH_TESTS)
def test_seed_tests_pass_before_and_after_reference(tmp_path, task_id, with_reference):
    """The specs say existing tests must keep working, so they must work to begin with."""
    ws = _workspace(tmp_path, task_id, with_reference)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                       cwd=ws, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX permissions")
def test_answers_are_unreadable_while_a_system_works(tmp_path, monkeypatch):
    from eval import bench_vs_claude_code as bench
    answers = tmp_path / "tasks"
    (answers / "t" / "hidden").mkdir(parents=True)
    secret = answers / "t" / "hidden" / "x.py"
    secret.write_text("answer")
    monkeypatch.setattr(bench, "TASKS_DIR", str(answers))
    monkeypatch.setattr(bench, "RUNS_DIR", str(tmp_path / "runs"))
    with pytest.raises(RuntimeError):
        with bench.answers_locked():
            with pytest.raises(PermissionError):
                os.listdir(answers)
            with pytest.raises(PermissionError):
                secret.read_text()
            raise RuntimeError("system crashed")
    assert secret.read_text() == "answer"
