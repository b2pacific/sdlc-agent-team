#!/usr/bin/env python3
"""Does the hub's checker (hub/checker.py) catch bugs, and what does it cost?

The code is already written, with one planted bug or none. The checker must report the
buggy versions and pass the clean ones. The workspace holds what a session that made this
mistake would have left: real code and tests, minus the tests that would have exposed it.

    python eval/bug_catch/run.py                      # all 15 cases, 5 at a time
    python eval/bug_catch/run.py --only cron_star_step_is_unrestricted
    python eval/bug_catch/run.py --model opus --model sonnet     # compare models
    python eval/bug_catch/run.py --build-only         # prepare the cases, no model calls

Costs real model usage. Prints a table and writes eval/bug_catch/runs/bugs-<time>.json.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import concurrent.futures
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
TASKS = os.path.join(HERE, "tasks")
RUNS = os.path.join(HERE, "runs")


def _git(ws: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=bench", "-c", "user.email=bench@localhost", *args],
        cwd=ws, check=True, capture_output=True, text=True).stdout.strip()


def _failing_tests(ws: str, *args: str) -> set[str]:
    """Names of the test functions that fail in *ws*."""
    with tempfile.TemporaryDirectory() as tmp:
        xml = os.path.join(tmp, "r.xml")
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                            f"--junitxml={xml}", *args], cwd=ws, capture_output=True, text=True,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=120)
        if r.returncode not in (0, 1):
            raise RuntimeError(f"tests did not run: {r.stdout[-800:]}{r.stderr[-400:]}")
        return {c.get("name", "").split("[")[0] for c in ET.parse(xml).iter("testcase")
                if c.find("failure") is not None or c.find("error") is not None}


def _drop_tests(path: str, names: set[str]) -> None:
    source = open(path, encoding="utf-8").read()
    lines = source.splitlines(keepends=True)
    doomed = [n for n in ast.walk(ast.parse(source))
              if isinstance(n, ast.FunctionDef) and n.name in names]
    for node in sorted(doomed, key=lambda n: -n.lineno):
        first = min([node.lineno] + [d.lineno for d in node.decorator_list])
        del lines[first - 1:node.end_lineno]
    text = "".join(lines)
    ast.parse(text)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def hidden_failures(ws: str, task: str) -> set[str]:
    """Which of the task's hidden tests fail in *ws*."""
    dest = os.path.join(ws, "hidden_tests")
    shutil.copytree(os.path.join(TASKS, task, "hidden"), dest)
    try:
        return _failing_tests(ws, "-o", "python_files=bench_hidden_*.py", "hidden_tests")
    finally:
        shutil.rmtree(dest)


def build(case: tuple, ws: str) -> tuple[str, int]:
    """Create the workspace. Returns (starting commit, coder tests removed)."""
    _, task, path, old, new = case
    seed = os.path.join(TASKS, task, "seed")
    shutil.copytree(seed, ws) if os.path.isdir(seed) else os.makedirs(ws)
    _git(ws, "init", "-q", "-b", "main")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "--allow-empty", "-m", "starting point")
    start = _git(ws, "rev-parse", "HEAD")
    code = os.path.join(HERE, "code", task)
    shutil.copytree(code, ws, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    if path:
        full = os.path.join(ws, path)
        source = open(full, encoding="utf-8").read()
        if source.count(old) != 1:
            raise RuntimeError(f"{case[0]}: the code to change occurs {source.count(old)} times")
        with open(full, "w", encoding="utf-8") as f:
            f.write(source.replace(old, new))
    failing = _failing_tests(ws)
    for folder, _, files in os.walk(code):
        for name in files:
            if name.startswith("test_"):
                rel = os.path.relpath(os.path.join(folder, name), code)
                _drop_tests(os.path.join(ws, rel), failing)
    if failing and (left := _failing_tests(ws)):
        raise RuntimeError(f"{case[0]}: tests still fail: {left}")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "feat: implement the task")
    return start, len(failing)


def prepare(case: tuple, scratch: str, model: str = "") -> dict:
    name, task_name = case[:2]
    if model:
        name += f"--{model}"
    folder = os.path.join(scratch, name)
    os.makedirs(folder)
    ws = os.path.join(folder, task_name)
    start, removed = build(case, ws)
    with open(os.path.join(TASKS, task_name, "task.json")) as f:
        description = json.load(f)["description"]
    return {"name": name, "bug": bool(case[2]), "folder": folder, "ws": ws, "start": start,
            "removed": removed, "description": description, "model": model}


@contextlib.contextmanager
def answers_locked():
    """The agents can read files outside their workspace; keep the answers out of reach."""
    os.chmod(HERE, 0o000)
    try:
        yield
    finally:
        os.chmod(HERE, 0o755)


async def _ask(case: dict):
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query
    from hub import checker
    from hub.terminals import claude_path

    specific = checker.options()
    if case["model"]:
        specific["model"] = case["model"]
    options = ClaudeAgentOptions(cwd=case["ws"], cli_path=claude_path(), permission_mode="dontAsk", **specific)
    result = None
    async for message in query(prompt=checker.prompt(case["description"], case["start"]), options=options):
        if isinstance(message, ResultMessage):
            result = message        # no early return: let the session close properly
    return result


def check(case: dict) -> dict:
    """Run the checker on one prepared case."""
    from hub import checker
    from hub.gitrepo import fingerprint

    out = {"case": case["name"], "bug": case["bug"], "verdict": "", "error": "", "cost": 0.0}
    before, t0 = fingerprint(case["ws"]), time.time()
    try:
        result = asyncio.run(asyncio.wait_for(_ask(case), 1200))
        out["cost"], out["report"] = round(result.total_cost_usd or 0, 4), result.result or ""
        out["verdict"] = checker.verdict(out["report"])
        if result.is_error:
            out["error"] = out["report"][:300] or result.subtype
        elif out["verdict"] == "unclear":
            out["error"] = "no clear verdict"
        elif fingerprint(case["ws"]) != before:
            out["error"] = "the checker changed the project"
    except Exception as e:  # noqa: BLE001 — reported, never counted as a catch
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    out["seconds"] = round(time.time() - t0)
    print(f"[bugs] {case['name']}: {out['error'] or out['verdict']} ${out['cost']:.2f} {out['seconds']}s", flush=True)
    return out


def summary(rows: list[dict]) -> str:
    ok = [r for r in rows if not r["error"]]
    bugs, clean = [r for r in ok if r["bug"]], [r for r in ok if not r["bug"]]
    lines = ["| Case | Result | Cost | Time |", "|---|---|---|---|"]
    for r in rows:
        good = not r["error"] and (r["verdict"] == "problems") == r["bug"]
        lines.append(f"| {r['case']} | {'✅' if good else '❌'} {r['error'] or r['verdict']} | ${r['cost']:.2f} "
                     f"| {r['seconds']}s |")
    lines += ["", f"Bugs caught: {sum(r['verdict'] == 'problems' for r in bugs)}/{len(bugs)}. "
              f"Clean code wrongly rejected: {sum(r['verdict'] == 'problems' for r in clean)}/{len(clean)}. "
              f"Errors: {len(rows) - len(ok)}. Cost: ${sum(r['cost'] for r in rows):.2f}."]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", action="append", help="case id (repeatable)")
    ap.add_argument("--jobs", type=int, default=5)
    ap.add_argument("--model", action="append", help="repeat to compare several")
    ap.add_argument("--build-only", action="store_true", help="prepare the cases, no model calls")
    args = ap.parse_args()
    sys.path.insert(0, ROOT)
    from eval.bug_catch.cases import CASES
    from hub.__main__ import clean_environment
    clean_environment()
    cases = [c for c in CASES if not args.only or c[0] in args.only]
    # Outside the repo: no answers or CLAUDE.md in a parent folder.
    scratch = os.path.realpath(tempfile.mkdtemp(prefix="work-"))
    try:
        with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
            ready = list(pool.map(
                lambda cm: prepare(cm[0], scratch, cm[1]),
                [(c, m) for m in args.model or [""] for c in cases]))
            for case in ready:
                print(f"{case['name']}: ready, {case['removed']} coder test(s) removed")
            if args.build_only:
                return 0
            import hub.checker, hub.terminals  # noqa: E401,F401 (before the lock)
            with answers_locked():
                rows = list(pool.map(check, ready))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    os.makedirs(RUNS, exist_ok=True)
    path = os.path.join(RUNS, time.strftime("bugs-%Y%m%d-%H%M%S.json"))
    with open(path, "w") as f:
        json.dump({"rows": rows}, f, indent=2)
    print("\n" + summary(rows) + f"\n\nwrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
