#!/usr/bin/env python3
"""Head-to-head benchmark: the agent team vs plain Claude Code.

"Better than Claude Code" has to be measured, not claimed. Each task in
eval/bench/tasks/<id>/ is solved independently by both systems, from the same
starting point, and scored the same way:

- task.json   the spec both systems receive verbatim (precise enough that the
              hidden tests are fair)
- seed/       optional starting repository (bug-fix / add-to-existing tasks)
- hidden/     acceptance tests NEITHER system ever sees; they are copied in
              only after the system finishes, and run in the command sandbox
- neither system can read this folder or earlier runs while it works
- reference/  a known-good solution; the hidden tests are validated against it
              (tests/test_bench_tasks.py) and it fixes each task's test count

Systems:
- team: the full orchestrator (router → … → verifier) with the user's config.
- claude_code: headless `claude -p` with the spec, in Claude Code's own bash
  sandbox, with the SAME network allowlist as the team, the team's smart model,
  and a per-task budget cap. It cannot ask questions (neither can the team in
  an unattended run).

Metrics per task and system: hidden tests passed / total, cost (USD), wall
time, final status, and whether a human was needed (team: needs_input).

    python eval/bench_vs_claude_code.py                    # all tasks, both systems
    python eval/bench_vs_claude_code.py --only lru_cache   # one task
    python eval/bench_vs_claude_code.py --systems claude_code
    python eval/bench_vs_claude_code.py --max-runs 1       # one piece, then stop
    python eval/bench_vs_claude_code.py --resume latest --max-runs 1   # the next piece

Writes eval/bench/runs/<timestamp>/{REPORT.md,results.json} and keeps each
system's final workspace for inspection.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TASKS_DIR = os.path.join(ROOT, "eval", "bench", "tasks")
RUNS_DIR = os.path.join(ROOT, "eval", "bench", "runs")
RESULTS_LOG = os.path.join(ROOT, "eval", "bench", "RESULTS.md")
HIDDEN_DIRNAME = ".bench_hidden"

_SESSION_VARS = (
    "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS",
)


# --------------------------------------------------------------------------- scoring
def run_hidden_tests(workspace: str, hidden_dir: str, python: str = sys.executable,
                     sandboxed: bool = True, timeout: int = 300) -> dict:
    """Copy the hidden tests in, run them, remove them. Returns counts."""
    dest = os.path.join(workspace, HIDDEN_DIRNAME)
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(hidden_dir, dest)
    # The report goes inside the workspace: the only place every sandbox lets
    # pytest write, and it is removed with the hidden tests.
    report = f"{HIDDEN_DIRNAME}/r.xml"
    # Hidden files are named bench_hidden_*.py so they never clash with the
    # systems' own test modules; tell pytest to collect that pattern.
    # A list, not a string: cmd.exe on Windows doesn't understand single quotes.
    cmd = [python, "-m", "pytest", "-q", "-p", "no:cacheprovider",
           "-o", "python_files=bench_hidden_*.py", f"--junitxml={report}", HIDDEN_DIRNAME]
    try:
        if sandboxed:
            from utils import sandbox
            r = sandbox.run(cmd, cwd=workspace, timeout=timeout)
        else:
            r = subprocess.run(cmd, cwd=workspace, capture_output=True,
                               text=True, timeout=timeout)
        output = (r.stdout + r.stderr)[-3000:]
    except subprocess.TimeoutExpired:
        output = "hidden tests timed out"
    except BaseException:  # never leave the answers behind
        shutil.rmtree(dest, ignore_errors=True)
        raise
    res ={"passed": 0, "failed": 0, "total": 0, "error": "", "output": output}
    try:
        root = ET.parse(os.path.join(workspace, report)).getroot()
        suites = [root] if root.tag == "testsuite" else list(root)
        tests = sum(int(s.get("tests", 0)) for s in suites)
        bad = sum(int(s.get("failures", 0)) + int(s.get("errors", 0)) for s in suites)
        skipped = sum(int(s.get("skipped", 0)) for s in suites)
        res.update(total=tests, failed=bad, passed=tests - bad - skipped)
    except (OSError, ET.ParseError) as e:
        res["error"] = f"no test report ({e})"
    finally:
        shutil.rmtree(dest, ignore_errors=True)
    return res


def _fresh_workspace(task_id: str, dest: str) -> str:
    seed = os.path.join(TASKS_DIR, task_id, "seed")
    if os.path.isdir(seed):
        shutil.copytree(seed, dest)
    else:
        os.makedirs(dest)
    g = ["git", "-c", "user.name=bench", "-c", "user.email=bench@localhost"]
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=dest, check=True)
    subprocess.run(g + ["add", "-A"], cwd=dest, check=True)
    subprocess.run(g + ["commit", "-q", "--allow-empty", "-m", "benchmark starting point"],
                   cwd=dest, check=True)
    return dest


def expected_total(task_id: str) -> int:
    """Number of hidden tests, measured on the reference solution."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = os.path.join(tmp, "ws")
        seed = os.path.join(TASKS_DIR, task_id, "seed")
        shutil.copytree(seed, ws) if os.path.isdir(seed) else os.makedirs(ws)
        shutil.copytree(os.path.join(TASKS_DIR, task_id, "reference"), ws, dirs_exist_ok=True)
        r = run_hidden_tests(ws, os.path.join(TASKS_DIR, task_id, "hidden"), sandboxed=False)
    if r["failed"] or not r["total"]:
        raise RuntimeError(f"{task_id}: hidden tests don't pass on the reference: {r}")
    return r["total"]


# --------------------------------------------------------------------------- isolation
def _unlock(mode: int = 0o755) -> None:
    for d in (TASKS_DIR, RUNS_DIR):
        if os.path.isdir(d):
            os.chmod(d, mode)


@contextlib.contextmanager
def answers_locked():
    """Make the task set and all earlier runs unreadable while a system works.

    Both systems may read files outside their workspace, and they do: the
    team's context scout once found the task folder, which also holds the
    hidden tests and the reference solution. Workspaces live outside the repo
    for the same reason.
    """
    _unlock(0o000)
    try:
        yield
    finally:
        _unlock()


# --------------------------------------------------------------------------- systems
def run_team(task: dict, ws: str, run_dir: str) -> dict:
    from db.schema import initialize_db
    from db.manager import DatabaseManager
    from main import seed_risk_rules
    from orchestrator.orchestrator import Orchestrator
    from utils import decider
    import config
    config.ISOLATED_CHECKOUTS = False   # ws is already a throwaway copy, and is what gets scored

    dbp = os.path.join(run_dir, f"team_{task['id']}.db")
    initialize_db(dbp)
    db = DatabaseManager(dbp)
    seed_risk_rules(db)
    orch = Orchestrator(db)
    tid = f"bench_{task['id']}_{int(time.time())}"
    db.create_task(tid, task["description"], workspace_path=ws)
    orch._run_pipeline(tid)
    row = db.get_task(tid)
    meta = db.get_task_metadata(tid)
    pipeline = db.get_pipeline(tid) or {}
    return {
        "status": row["status"],
        "cost_usd": float(meta.get("cost_usd_total") or 0.0),
        "cost_by_stage": {a: round(u.get("cost_usd", 0.0), 4)
                          for a, u in (meta.get("usage_by_stage") or {}).items()},
        "pipeline": pipeline.get("pipeline_type", ""),
        "human_needed": row["status"] == "needs_input",
        "autonomous_decisions": len([d for d in decider.decisions_for(db, tid)
                                     if d.get("decision") == "answer"]),
        "error": (row.get("last_error") or "")[:500],
    }


def run_claude_code(task: dict, ws: str, run_dir: str, model: str, budget: float,
                    timeout: int) -> dict:
    import config
    settings = {"sandbox": {
        "enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
        "network": {"allowedDomains": list(config.SANDBOX_ALLOWED_DOMAINS)},
    }}
    env = {k: v for k, v in os.environ.items()
           if k not in _SESSION_VARS and k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    argv = ["claude", "-p", task["description"] + "\n\nWork in the current directory.",
            "--output-format", "json", "--permission-mode", "acceptEdits",
            "--allowedTools", "Bash", "--settings", json.dumps(settings),
            "--strict-mcp-config", "--no-session-persistence",
            "--max-budget-usd", str(budget)]
    if model:
        argv += ["--model", model]
    try:
        r = subprocess.run(argv, cwd=ws, env=env, capture_output=True, text=True, timeout=timeout)
        out = r.stdout
    except subprocess.TimeoutExpired as e:
        return {"status": "timeout", "cost_usd": 0.0, "human_needed": False,
                "error": f"timed out after {timeout}s", "stdout": str(e.stdout or "")[-500:]}
    try:
        d = json.loads(out)
    except ValueError:
        return {"status": "error", "cost_usd": 0.0, "human_needed": False,
                "error": (r.stderr or out)[-500:]}
    from utils import usage_pause
    if usage_pause.looks_like_usage_limit(d.get("result") or ""):
        usage_pause.trip(d["result"])
        return {"status": "usage_limit", "cost_usd": float(d.get("total_cost_usd") or 0.0),
                "human_needed": False, "error": d["result"][:200]}
    return {
        "status": "error" if d.get("is_error") else "completed",
        "cost_usd": float(d.get("total_cost_usd") or 0.0),
        "turns": d.get("num_turns"),
        "human_needed": False,
        "error": (d.get("result") or "")[:300] if d.get("is_error") else "",
    }


def _wait_for_reset() -> None:
    from utils import usage_pause
    until = usage_pause.paused_until()
    print(f"[bench] usage limit: waiting until "
          f"{time.strftime('%H:%M', time.localtime(until))} before continuing", flush=True)
    while usage_pause.is_paused():
        time.sleep(min(60, max(1, until - time.time())))


def load_run(name: str) -> tuple[str, list[dict]]:
    """An earlier run's folder and its valid results."""
    if name == "latest":
        name = max((d for d in os.listdir(RUNS_DIR)
                    if os.path.isdir(os.path.join(RUNS_DIR, d))), default="")
    run_dir = os.path.join(RUNS_DIR, os.path.basename(name.rstrip("/")))
    if not name or not os.path.isdir(run_dir):
        raise SystemExit(f"no such run: {name or 'latest'}")
    path = os.path.join(run_dir, "results.json")
    results = json.load(open(path)) if os.path.exists(path) else []
    return run_dir, [r for r in results if not r.get("invalid")]


# --------------------------------------------------------------------------- report
def _report(results: list[dict], run_dir: str, model: str) -> str:
    def agg(system):
        rs = [r for r in results if r["system"] == system and not r.get("invalid")]
        if not rs:
            return None
        return {
            "tasks": len(rs),
            "fully_solved": sum(1 for r in rs if r["score"]["passed"] == r["expected"]),
            "tests_passed": sum(r["score"]["passed"] for r in rs),
            "tests_total": sum(r["expected"] for r in rs),
            "cost": sum(r["meta"]["cost_usd"] for r in rs),
            "wall": sum(r["wall_s"] for r in rs),
            "human": sum(1 for r in rs if r["meta"].get("human_needed")),
        }
    lines = [f"# Team vs Claude Code — {os.path.basename(run_dir)}", "",
             f"Claude Code model: `{model or 'default'}`. Hidden acceptance tests; neither "
             f"system saw them.", "", "## Totals", "",
             "| System | Fully solved | Hidden tests passed | Cost | Wall time | Human needed |",
             "|---|---|---|---|---|---|"]
    for system in ("team", "claude_code"):
        a = agg(system)
        if a:
            lines.append(
                f"| {system} | {a['fully_solved']}/{a['tasks']} | {a['tests_passed']}/{a['tests_total']} "
                f"| ${a['cost']:.2f} | {a['wall']:.0f}s | {a['human']} |")
    lines += ["", "## Per task", "",
              "| Task | Difficulty | System | Pipeline | Hidden tests | Status | Cost | Wall |",
              "|---|---|---|---|---|---|---|---|"]
    for r in results:
        s = r["score"]
        mark = "⚠️ invalid (usage limit)" if r.get("invalid") else (
            "✅" if s["passed"] == r["expected"] else "❌")
        lines.append(
            f"| {r['task']} | {r['difficulty']} | {r['system']} | {r['meta'].get('pipeline') or '—'} | {mark} {s['passed']}/{r['expected']} "
            f"| {r['meta']['status']} | ${r['meta']['cost_usd']:.2f} | {r['wall_s']:.0f}s |")
    failures = [r for r in results if r["score"]["passed"] != r["expected"]]
    if failures:
        lines += ["", "## Failing hidden-test output", ""]
        for r in failures:
            lines += [f"### {r['task']} — {r['system']}", "```",
                      (r["score"]["error"] or "") + "\n" + r["score"]["output"][-1500:], "```"]
    return "\n".join(lines) + "\n"


def log_run(results: list[dict], run_dir: str, model: str, path: str = "",
            commit: str = "") -> None:
    """Add this run to RESULTS.md, which is in git (the run folders are not).

    A resumed run replaces its own earlier entry."""
    path = path or RESULTS_LOG
    name = os.path.basename(run_dir)
    commit = commit or subprocess.run(["git", "describe", "--always", "--dirty"], cwd=ROOT,
                                      capture_output=True, text=True).stdout.strip()
    report = _report(results, run_dir, model)
    tables = report.split("## Totals", 1)[1].split("## Failing hidden-test output")[0]
    stages: dict[str, float] = {}
    for r in results:
        for agent, cost in (r["meta"].get("cost_by_stage") or {}).items():
            stages[agent] = stages.get(agent, 0.0) + cost
    entry = [f"<!-- run {name} -->", f"## Run {name}", "",
             f"Code: `{commit}`. Smart model: `{model or 'default'}`.", "",
             tables.replace("## Per task", "### Per task").strip()]
    if stages:
        entry += ["", "Team cost by stage: " + ", ".join(
            f"{a} ${c:.2f}" for a, c in sorted(stages.items(), key=lambda x: -x[1])) + "."]
    entry = "\n".join(entry) + f"\n<!-- end {name} -->\n"
    text = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    start, end = text.find(f"<!-- run {name} -->"), text.find(f"<!-- end {name} -->")
    if start >= 0 and end >= 0:
        text = text[:start] + entry + text[end + len(f"<!-- end {name} -->\n"):]
    else:
        text = text.rstrip("\n") + "\n\n" + entry
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", action="append", help="task id (repeatable)")
    ap.add_argument("--systems", default="team,claude_code")
    ap.add_argument("--cc-budget", type=float, default=3.0, help="Claude Code $ cap per task")
    ap.add_argument("--cc-timeout", type=int, default=1800)
    ap.add_argument("--limit-retries", type=int, default=1,
                    help="re-runs of a task after waiting out a usage limit")
    ap.add_argument("--resume", metavar="RUN",
                    help="continue an earlier run (its folder name, or 'latest'): "
                         "finished task/system pairs are kept, the rest are run")
    ap.add_argument("--max-runs", type=int, default=0,
                    help="stop after this many task/system runs (0 = no limit); "
                         "continue later with --resume")
    args = ap.parse_args()

    _unlock()       # in case an earlier run was killed while they were locked
    import config
    model = config.CLAUDE_CODE_SMART_MODEL if hasattr(config, "CLAUDE_CODE_SMART_MODEL") else ""
    tasks = [json.load(open(os.path.join(TASKS_DIR, t, "task.json"), encoding="utf-8"))
             for t in sorted(os.listdir(TASKS_DIR))
             if os.path.isdir(os.path.join(TASKS_DIR, t)) and (not args.only or t in args.only)]
    systems = [s.strip() for s in args.systems.split(",") if s.strip()]
    if args.resume:
        run_dir, results = load_run(args.resume)
    else:
        run_dir, results = os.path.join(RUNS_DIR, time.strftime("%Y%m%d-%H%M%S")), []
        os.makedirs(run_dir)
    done = {(r["task"], r["system"]) for r in results}
    runs = 0
    for task in tasks:
        expected = expected_total(task["id"])
        for system in systems:
            if (task["id"], system) in done or (args.max_runs and runs >= args.max_runs):
                continue
            runs += 1
            for attempt in range(1, args.limit_retries + 2):
                from utils import usage_pause
                if usage_pause.is_paused():
                    _wait_for_reset()
                wsdir = os.path.join(run_dir, task["id"], system + (f"_try{attempt}" if attempt > 1 else ""))
                # Outside the repo, so neither the answers nor this project's own
                # CLAUDE.md are in a parent folder. Moved to run_dir afterwards.
                scratch = os.path.realpath(tempfile.mkdtemp(prefix="work-"))
                ws = _fresh_workspace(task["id"], os.path.join(scratch, task["id"]))
                print(f"[bench] {task['id']} / {system} …", flush=True)
                t0 = time.time()
                started = time.time()
                try:
                    with answers_locked():
                        meta = (run_team(task, ws, scratch) if system == "team" else
                                run_claude_code(task, ws, scratch, model, args.cc_budget, args.cc_timeout))
                except Exception as e:  # noqa: BLE001 — a crash is a scored failure
                    meta = {"status": "crashed", "cost_usd": 0.0, "error": repr(e)[:500]}
                wall = time.time() - t0
                # The account's usage limit is infrastructure, not a result:
                # wait for the reset and run this task/system again.
                if usage_pause.tripped_since(started) or meta.get("status") == "usage_limit":
                    meta["status"] = "usage_limit"
                    if attempt <= args.limit_retries:
                        print(f"[bench] {task['id']} / {system}: hit the usage limit — "
                              f"will retry after reset", flush=True)
                        continue
                break
            score = run_hidden_tests(ws, os.path.join(TASKS_DIR, task["id"], "hidden"))
            score["total"] = max(score["total"], expected)
            shutil.rmtree(wsdir, ignore_errors=True)    # left by an interrupted run
            shutil.copytree(scratch, wsdir, symlinks=True)
            shutil.rmtree(scratch, ignore_errors=True)
            results.append({"task": task["id"], "difficulty": task["difficulty"],
                            "system": system, "expected": expected, "score": score,
                            "meta": meta, "wall_s": round(wall, 1),
                            "invalid": meta.get("status") == "usage_limit"})
            print(f"[bench] {task['id']} / {system}: {score['passed']}/{expected} hidden tests, "
                  f"${meta.get('cost_usd', 0):.2f}, {wall:.0f}s, status={meta.get('status')}",
                  flush=True)
            json.dump(results, open(os.path.join(run_dir, "results.json"), "w"), indent=2)
    report = _report(results, run_dir, model)
    open(os.path.join(run_dir, "REPORT.md"), "w", encoding="utf-8").write(report)
    log_run(results, run_dir, model)
    print("\n" + report)
    print(f"[bench] wrote {run_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
