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


def test_resume_runs_only_what_is_missing(tmp_path, monkeypatch):
    from eval import bench_vs_claude_code as bench
    tasks, runs = tmp_path / "tasks", tmp_path / "runs"
    for t in ("a", "b"):
        (tasks / t).mkdir(parents=True)
        (tasks / t / "task.json").write_text(json.dumps(
            {"id": t, "difficulty": "easy", "description": t}))
    calls = []

    def system(name):
        def run(task, ws, *_):
            calls.append((task["id"], name))
            return {"status": "completed", "cost_usd": 1.0}
        return run
    monkeypatch.setattr(bench, "TASKS_DIR", str(tasks))
    monkeypatch.setattr(bench, "RUNS_DIR", str(runs))
    monkeypatch.setattr(bench, "RESULTS_LOG", str(tmp_path / "RESULTS.md"))
    monkeypatch.setattr(bench, "expected_total", lambda t: 1)
    monkeypatch.setattr(bench, "run_hidden_tests", lambda *a, **k: {
        "passed": 1, "failed": 0, "total": 1, "error": "", "output": ""})
    monkeypatch.setattr(bench, "run_team", system("team"))
    monkeypatch.setattr(bench, "run_claude_code", system("claude_code"))

    def main(*argv):
        monkeypatch.setattr(sys, "argv", ["bench", *argv])
        assert bench.main() == 0
    main("--max-runs", "1")
    assert calls == [("a", "team")]
    # An invalid (usage limit) result is run again.
    path = next(runs.iterdir()) / "results.json"
    saved = json.loads(path.read_text())
    path.write_text(json.dumps(saved + [{**saved[0], "system": "claude_code", "invalid": True}]))
    main("--resume", "latest")
    assert calls == [("a", "team"), ("a", "claude_code"), ("b", "team"), ("b", "claude_code")]
    assert len(list(runs.iterdir())) == 1 and len(json.loads(path.read_text())) == 4
    main("--resume", "latest")
    assert len(calls) == 4


def test_every_run_is_logged_once(tmp_path):
    from eval.bench_vs_claude_code import log_run
    log = tmp_path / "RESULTS.md"
    log.write_text("# log\n")

    def result(cost):
        return [{"task": "a", "difficulty": "easy", "system": "team", "expected": 1, "wall_s": 1,
                 "score": {"passed": 1, "total": 1, "error": "", "output": ""},
                 "meta": {"status": "qa_passed", "cost_usd": cost, "cost_by_stage": {"qa": cost}}}]
    log_run(result(1.0), "/x/run1", "m", str(log))
    log_run(result(2.0), "/x/run2", "m", str(log))
    log_run(result(3.0), "/x/run1", "m", str(log))      # resumed
    text = log.read_text()
    assert text.startswith("# log\n") and text.count("## Run run1") == 1
    assert "qa $3.00" in text and "qa $2.00" in text and "$1.00" not in text
