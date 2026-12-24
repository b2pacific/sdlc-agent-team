#!/usr/bin/env python3
"""Do the checking stages still catch bugs, and what do they cost?

The head-to-head benchmark can't answer that: the coding agent usually gets the
code right, so weaker checking scores the same and only looks cheaper. Here the
code is already written, with one planted bug (or none), and only the stages after
coding run: they must reject the buggy versions and accept the clean ones.

The workspace holds what a coding agent that made this mistake would have left:
its real code and tests, minus the tests that would have exposed the bug.

    python eval/bug_catch/run.py                      # all cases, 5 at a time
    python eval/bug_catch/run.py --only cron_star_step_is_unrestricted
    python eval/bug_catch/run.py --code /path/to/other/checkout   # compare versions
    python eval/bug_catch/run.py --verifier-only --verifier-model claude-opus-5-6 \\
        --verifier-model claude-sonnet-5-6     # what the verifier catches when QA missed it

Costs real model usage. Prints a table and writes eval/bench/runs/bugs-<time>.json.
"""
from __future__ import annotations

import argparse
import ast
import concurrent.futures
import contextlib
import contextvars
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
TASKS = os.path.join(ROOT, "eval", "bench", "tasks")
RUNS = os.path.join(ROOT, "eval", "bench", "runs")
CHECKING_STAGES = ("test_designer", "qa", "verifier")


def _git(ws: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=bench", "-c", "user.email=bench@localhost", *args],
        cwd=ws, check=True, capture_output=True, text=True).stdout.strip()


def _failing_tests(ws: str) -> set[str]:
    """Names of the test functions that fail in *ws*."""
    with tempfile.TemporaryDirectory() as tmp:
        xml = os.path.join(tmp, "r.xml")
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                            f"--junitxml={xml}"], cwd=ws, capture_output=True, text=True,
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


_verifier_model: contextvars.ContextVar[str] = contextvars.ContextVar("m", default="")


def prepare(case: tuple, scratch: str, model: str = "", verifier_only: bool = False) -> dict:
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
            "removed": removed, "description": description, "model": model,
            "verifier_only": verifier_only}


@contextlib.contextmanager
def answers_locked():
    """The agents can read files outside their workspace; keep the answers out of reach."""
    folders = [d for d in (TASKS, RUNS, HERE) if os.path.isdir(d)]
    for d in folders:
        os.chmod(d, 0o000)
    try:
        yield
    finally:
        for d in folders:
            os.chmod(d, 0o755)


def check(case: dict) -> dict:
    """Run the checking stages of build_and_test on one prepared case."""
    from db.manager import DatabaseManager
    from db.schema import initialize_db
    from orchestrator.agent_registry import registry
    from orchestrator.failure_predicates import FAILURE_PREDICATES
    from orchestrator.router import PIPELINE_TEMPLATES
    from agents.qa.agent import QAAgent
    from agents.test_designer.agent import TestDesignerAgent
    from agents.verifier.agent import VerifierAgent
    from main import seed_risk_rules
    from utils.llm_client import current_agent, get_stage_usage, reset_task_cost
    from utils.result_types import CodingResult, QAResult

    name = case["name"]
    dbp = os.path.join(case["folder"], "t.db")
    initialize_db(dbp)
    db = DatabaseManager(dbp)
    seed_risk_rules(db)
    db.create_task(name, case["description"], workspace_path=case["ws"])
    db.update_task_fields(name, original_commit=case["start"])
    agents = {"test_designer": TestDesignerAgent(db), "qa": QAAgent(db),
              "verifier": VerifierAgent(db)}
    outputs = {"coding": CodingResult(success=True, completed_steps=["implemented the task"])}
    if case["verifier_only"]:
        outputs["qa"] = QAResult(overall_status="passed", test_strategy="pytest",
                                 summary="All existing tests pass. No tests added.")
    _verifier_model.set(case["model"])
    out = {"case": name, "bug": case["bug"], "caught_by": "", "error": ""}
    reset_task_cost()
    t0 = time.time()
    try:
        for stage in PIPELINE_TEMPLATES["build_and_test"].stages:
            if stage.agent not in CHECKING_STAGES or stage.agent in outputs:
                continue
            current_agent.set(stage.agent)
            inputs = registry.get(stage.agent).resolve_inputs(db.get_task(name), outputs, db)
            result = agents[stage.agent].run(**inputs)
            outputs[stage.agent] = result
            if stage.agent == "verifier":
                out["oracles"] = [{k: o.get(k) for k in ("criterion", "passed", "output", "recheck")}
                                  for o in result.oracles]
            predicate = FAILURE_PREDICATES.get(stage.failure_predicate or "")
            if predicate and predicate(result):
                out["caught_by"] = stage.agent
                out["detail"] = str(getattr(result, "unmet_criteria", None)
                                    or [r for r in getattr(result, "results", [])
                                        if r.get("status") in ("failed", "error")])[:1500]
                break
    except Exception as e:  # noqa: BLE001 — reported, never counted as a catch
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    out["seconds"] = round(time.time() - t0)
    out["cost_by_stage"] = {a: round(u["cost_usd"], 4) for a, u in get_stage_usage().items()}
    out["cost"] = round(sum(out["cost_by_stage"].values()), 4)
    print(f"[bugs] {name}: {out['error'] or out['caught_by'] or 'accepted'} "
          f"${out['cost']:.2f} {out['seconds']}s", flush=True)
    return out


def summary(rows: list[dict]) -> str:
    ok = [r for r in rows if not r["error"]]
    bugs, clean = [r for r in ok if r["bug"]], [r for r in ok if not r["bug"]]
    lines = ["| Case | Result | Cost | Time |", "|---|---|---|---|"]
    for r in rows:
        verdict = r["error"] or (f"rejected by {r['caught_by']}" if r["caught_by"] else "accepted")
        good = not r["error"] and bool(r["caught_by"]) == r["bug"]
        lines.append(f"| {r['case']} | {'✅' if good else '❌'} {verdict} | ${r['cost']:.2f} "
                     f"| {r['seconds']}s |")
    lines += ["", f"Bugs caught: {sum(bool(r['caught_by']) for r in bugs)}/{len(bugs)}. "
              f"Clean code wrongly rejected: {sum(bool(r['caught_by']) for r in clean)}/{len(clean)}. "
              f"Errors: {len(rows) - len(ok)}. Cost: ${sum(r['cost'] for r in rows):.2f}."]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", action="append", help="case id (repeatable)")
    ap.add_argument("--jobs", type=int, default=5)
    ap.add_argument("--code", default=ROOT, help="checkout whose agents to run")
    ap.add_argument("--verifier-only", action="store_true",
                    help="skip QA and tell the verifier it found nothing")
    ap.add_argument("--verifier-model", action="append",
                    help="model for the verifier (repeat to compare several)")
    ap.add_argument("--build-only", action="store_true", help="prepare the cases, no model calls")
    args = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"))     # another checkout has no .env of its own
    sys.path.insert(0, os.path.abspath(args.code))
    # By path, so that --code decides where every other import comes from.
    import importlib.util
    spec = importlib.util.spec_from_file_location("bug_cases", os.path.join(HERE, "cases.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cases = [c for c in mod.CASES if not args.only or c[0] in args.only]
    # Outside the repo: no answers or CLAUDE.md in a parent folder.
    scratch = os.path.realpath(tempfile.mkdtemp(prefix="work-"))
    try:
        with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
            ready = list(pool.map(
                lambda cm: prepare(cm[0], scratch, cm[1], args.verifier_only),
                [(c, m) for m in args.verifier_model or [""] for c in cases]))
            for case in ready:
                print(f"{case['name']}: ready, {case['removed']} coder test(s) removed")
            if args.build_only:
                return 0
            import agents.qa.agent, agents.verifier.agent, orchestrator.router  # noqa: E401,F401
            configured = agents.verifier.agent.model_for
            agents.verifier.agent.model_for = lambda a: _verifier_model.get() or configured(a)
            with answers_locked():
                rows = list(pool.map(check, ready))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    os.makedirs(RUNS, exist_ok=True)
    path = os.path.join(RUNS, time.strftime("bugs-%Y%m%d-%H%M%S.json"))
    with open(path, "w") as f:
        json.dump({"code": os.path.abspath(args.code), "rows": rows}, f, indent=2)
    print("\n" + summary(rows) + f"\n\nwrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
