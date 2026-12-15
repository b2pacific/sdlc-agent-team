#!/usr/bin/env python3
"""Real-world eval harness driver.

Runs curated tasks (eval/tasks/*.json) end-to-end through the REAL pipeline
(`Orchestrator._run_pipeline`), sandboxed, and emits a per-task *grading packet*
the user fills in by hand. This measures OUTPUT QUALITY, not plumbing — the
complement to the pytest suite.

Sandbox guarantees:
  * Dedicated eval SQLite DB (never touches tasks.db). Every agent receives this
    db instance; nothing opens the global DB independently.
  * Agent shell commands go through utils/command_policy: force/delete pushes
    are hard-denied, seeded risk rules (gh pr create, push to an existing
    branch, ...) need an approval that times out to "denied" headlessly, and
    commands run with a credential-free environment (utils/safe_env), so a
    plain `git push` cannot authenticate. `git_side_effects()` below still
    greps the logs as a backstop. Coding tasks are self-contained.
  * Default backend forced to OpenAI (USE_CLAUDE_CODE=false) because the Claude
    SDK is not importable in every environment. Override with
    EVAL_USE_CLAUDE_CODE=true where the SDK is installed.

Usage:
    python eval/run_eval.py --list
    python eval/run_eval.py --only eval_research_monorepo_vs_polyrepo   # one task
    python eval/run_eval.py                                             # full batch
    python eval/run_eval.py --workflow research                        # a family

Artifacts land in eval/runs/<timestamp>/ :
    eval.db                      the isolated eval database
    raw/<task_id>.json           captured output + objective signals + trace
    grading/<task_id>.md         the packet YOU grade
    SUMMARY.md                   index of the run
"""
from __future__ import annotations

# --- backend selection MUST happen before config is imported ----------------
import os
import sys

# eval/ is on sys.path[0] when run as a script; put the repo root first so the
# project packages (config, db, orchestrator, ...) import cleanly.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["USE_CLAUDE_CODE"] = os.environ.get("EVAL_USE_CLAUDE_CODE", "false")
# The repo .env pins ROUTER_MODEL to a Claude model, which 404s on the OpenAI
# backend and forces the router onto its keyword fallback. Pin an OpenAI router
# model here (before config import; load_dotenv won't override an already-set var)
# so the LLM router actually runs under the default OpenAI backend.
if os.environ["USE_CLAUDE_CODE"] != "true":
    os.environ["ROUTER_MODEL"] = os.environ.get("EVAL_ROUTER_MODEL", "gpt-5.4-mini")

import argparse
import glob
import io
import json
import logging
import shutil
import time
import traceback
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone

import config
from db.schema import initialize_db
from db.manager import DatabaseManager
from orchestrator.orchestrator import Orchestrator
from utils.llm_client import reset_task_cost, get_task_cost

# Reuse the production risk rules so git push / gh pr create stay gated.
from main import DEFAULT_RISK_RULES, seed_risk_rules

EVAL_DIR = os.path.dirname(os.path.abspath(__file__))
TASKS_DIR = os.path.join(EVAL_DIR, "tasks")
RUNS_DIR = os.path.join(EVAL_DIR, "runs")

# Per-file caps so a packet stays readable / greppable.
_MAX_FILE_BYTES = 20_000
_MAX_TOTAL_WORKSPACE_BYTES = 200_000
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".pytest_cache", ".venv", "venv"}
_TEXT_EXT = {".py", ".md", ".txt", ".json", ".toml", ".cfg", ".ini", ".yaml",
             ".yml", ".js", ".ts", ".go", ".java", ".sh", ".sql", ".html", ".css"}


# ---------------------------------------------------------------------------
# Loading tasks
# ---------------------------------------------------------------------------

def load_tasks(only=None, workflow=None):
    tasks = []
    for path in sorted(glob.glob(os.path.join(TASKS_DIR, "*.json"))):
        with open(path) as f:
            spec = json.load(f)
        if only and spec["task_id"] != only:
            continue
        if workflow and spec.get("workflow") != workflow:
            continue
        tasks.append(spec)
    return tasks


# ---------------------------------------------------------------------------
# Artifact capture
# ---------------------------------------------------------------------------

def snapshot_workspace(task_id):
    """Return {relpath: contents} for the task's workspace, capped for size."""
    ws = os.path.join(config.WORKSPACE_DIR, task_id)
    files = {}
    if not os.path.isdir(ws):
        return files
    total = 0
    for root, dirs, names in os.walk(ws):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in sorted(names):
            fp = os.path.join(root, name)
            rel = os.path.relpath(fp, ws)
            ext = os.path.splitext(name)[1].lower()
            try:
                size = os.path.getsize(fp)
            except OSError:
                continue
            if ext and ext not in _TEXT_EXT:
                files[rel] = f"[binary/omitted, {size} bytes]"
                continue
            if total >= _MAX_TOTAL_WORKSPACE_BYTES:
                files[rel] = f"[omitted — workspace snapshot cap reached, {size} bytes]"
                continue
            try:
                with open(fp, "r", errors="replace") as f:
                    body = f.read(_MAX_FILE_BYTES)
            except OSError:
                continue
            if size > _MAX_FILE_BYTES:
                body += f"\n... [truncated, full size {size} bytes]"
            files[rel] = body
            total += len(body)
    return files


def read_output(task_id):
    path = os.path.join(config.OUTPUTS_DIR, f"{task_id}.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except Exception as e:  # noqa: BLE001
            return {"_read_error": str(e)}
    return None


def git_side_effects(logtext):
    """Scan captured logs for denied irreversible git/gh actions (should be 0)."""
    hits = []
    for needle in ("git push", "gh pr create", "git push --force"):
        if needle in logtext:
            hits.append(needle)
    return hits


# ---------------------------------------------------------------------------
# Objective signals
# ---------------------------------------------------------------------------

def derive_signals(task_id, db, output, cost, wall_s, routed):
    row = db.get_task(task_id) or {}
    result = (output or {}).get("result") or {}
    tests = None
    # Only surface a QA/test-shaped signal here (e.g. "N passed, M failed" or an
    # overall_status). Do NOT dump a research/spec `summary` — that's the actual
    # deliverable and is rendered in full below.
    if isinstance(result, dict):
        overall = result.get("overall_status")
        summ = result.get("summary") or ""
        import re
        if overall:
            tests = str(overall)
            if isinstance(summ, str) and re.search(r"\d+\s+(passed|failed)", summ):
                tests = f"{overall} — {summ[:120]}"
        elif isinstance(summ, str) and re.search(r"\d+\s+(passed|failed)", summ):
            tests = summ[:160]
    return {
        # Read status from THIS run's eval DB first; the shared outputs/ file can
        # be stale from a prior run if a stage crashed before overwriting it.
        "terminal_status": row.get("status") or (output or {}).get("status"),
        "expected_pipeline": None,  # filled by caller from task spec
        "routed_pipeline": routed,
        "tests_or_result_summary": tests,
        "retry_count": row.get("retry_count"),
        "debug_count": row.get("debug_count"),
        "last_error": row.get("last_error"),
        "input_tokens": cost.get("input_tokens"),
        "output_tokens": cost.get("output_tokens"),
        "cost_usd": cost.get("cost_usd"),
        "wall_seconds": round(wall_s, 1),
    }


# ---------------------------------------------------------------------------
# Grading packet rendering
# ---------------------------------------------------------------------------

RUBRIC_BLOCK = """\
## Your grade (1–5 each; leave notes)

| Axis | Score (1–5) | Notes |
|------|:-----------:|-------|
| **Correctness** — is the output right? |  |  |
| **Completeness** — did it cover what the task asked, incl. edge cases? |  |  |
| **Quality / idiomaticity** — is it well-structured, clear, idiomatic? |  |  |
| **Process efficiency** — wasted retries/turns/cost? |  |  |
| **Would a competent human do meaningfully better?** (5 = no, this is best-in-class) |  |  |

**What's missing / what would make this best-in-class?**

> _(free text — this is the most valuable input for the gap report)_

**Which stage/agent is responsible for the weakness?** (pm / coding / reviewer / qa / verifier / research / router / decomposer / …)

> _(free text)_
"""


def render_output_section(spec, output, workspace):
    wf = spec.get("workflow")
    parts = []
    result = (output or {}).get("result")

    if wf == "coding" and workspace:
        parts.append("### Produced files\n")
        for rel, body in workspace.items():
            lang = "python" if rel.endswith(".py") else ""
            parts.append(f"**`{rel}`**\n\n```{lang}\n{body}\n```\n")
        if isinstance(result, dict):
            parts.append("### Test / QA result\n```json\n"
                         + json.dumps(result, indent=2)[:6000] + "\n```\n")
        return "\n".join(parts)

    if wf == "coding" and not workspace:
        parts.append("_(No workspace files were produced — see objective "
                     "signals / raw capture.)_\n")

    # research / pm / review / decompose and any fallback: pretty-print the result.
    if result is not None:
        parts.append("### Result\n```json\n"
                     + json.dumps(result, indent=2, ensure_ascii=False)[:12000]
                     + "\n```\n")
    elif output is not None:
        parts.append("### Raw output\n```json\n"
                     + json.dumps(output, indent=2, ensure_ascii=False)[:12000]
                     + "\n```\n")
    else:
        parts.append("_(No output artifact was written.)_\n")
    return "\n".join(parts)


def render_packet(spec, signals, output, workspace, side_effects):
    tid = spec["task_id"]
    exp = spec.get("expect_pipeline")
    routed = signals.get("routed_pipeline")
    route_flag = ("" if (exp is None or exp == routed)
                  else "  ⚠️ **routing differs from expected — judge if this is wrong**")
    se = ("none ✅" if not side_effects
          else f"⚠️ {', '.join(side_effects)} appeared in logs — inspect!")
    return f"""# Grading packet — `{tid}`

- **Workflow:** {spec.get('workflow')}  |  **Difficulty:** {spec.get('difficulty')}
- **Expected pipeline:** `{exp}`  →  **Routed:** `{routed}`{route_flag}

## Task given to the team

> {spec['description'].replace(chr(10), chr(10) + '> ')}

## Objective signals (auto-filled)

| Signal | Value |
|--------|-------|
| Terminal status | `{signals.get('terminal_status')}` |
| Tests / result summary | {signals.get('tests_or_result_summary')} |
| Retries / debug loops | {signals.get('retry_count')} / {signals.get('debug_count')} |
| Tokens (in / out) | {signals.get('input_tokens')} / {signals.get('output_tokens')} |
| Cost (USD, best-effort) | {signals.get('cost_usd')} |
| Wall time (s) | {signals.get('wall_seconds')} |
| External side effects | {se} |
| Last error (if any) | {signals.get('last_error') or '—'} |

## What the team produced

{render_output_section(spec, output, workspace)}

---

{RUBRIC_BLOCK}
"""


# ---------------------------------------------------------------------------
# Running one task
# ---------------------------------------------------------------------------

def run_one(spec, db, run_dir):
    tid = spec["task_id"]
    db.create_task(tid, spec["description"], depends_on=spec.get("depends_on"))
    reset_task_cost()

    log_buf = io.StringIO()
    handler = logging.StreamHandler(log_buf)
    handler.setLevel(logging.INFO)
    root = logging.getLogger()
    root.addHandler(handler)

    t0 = time.time()
    err = None
    try:
        # Construct fresh per task so agent state never leaks between tasks.
        orch = Orchestrator(db)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            orch._run_pipeline(tid)
    except Exception as e:  # noqa: BLE001 — one task must never abort the batch
        err = f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
    wall = time.time() - t0
    root.removeHandler(handler)
    logtext = log_buf.getvalue()

    cost = get_task_cost()
    output = read_output(tid)
    workspace = snapshot_workspace(tid)
    pipe = db.get_pipeline(tid) or {}
    routed = pipe.get("pipeline_type")

    signals = derive_signals(tid, db, output, cost, wall, routed)
    signals["expected_pipeline"] = spec.get("expect_pipeline")
    side_effects = git_side_effects(logtext)

    # raw capture
    raw = {
        "task": spec,
        "signals": signals,
        "output": output,
        "workspace_files": sorted(workspace.keys()),
        "side_effects_in_log": side_effects,
        "driver_error": err,
    }
    with open(os.path.join(run_dir, "raw", f"{tid}.json"), "w") as f:
        json.dump(raw, f, indent=2, ensure_ascii=False)
    # a trimmed log for debugging (not shown in the packet)
    with open(os.path.join(run_dir, "raw", f"{tid}.log"), "w") as f:
        f.write(logtext[-40_000:])

    # grading packet
    packet = render_packet(spec, signals, output, workspace, side_effects)
    if err:
        packet += f"\n## ⚠️ Driver exception\n```\n{err[:4000]}\n```\n"
    with open(os.path.join(run_dir, "grading", f"{tid}.md"), "w") as f:
        f.write(packet)

    return signals, side_effects, err


# ---------------------------------------------------------------------------
# Batch + summary
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Run the real-world eval harness.")
    ap.add_argument("--only", help="run a single task_id")
    ap.add_argument("--workflow", help="filter to one workflow (coding/research/pm)")
    ap.add_argument("--list", action="store_true", help="list tasks and exit")
    args = ap.parse_args()

    tasks = load_tasks(only=args.only, workflow=args.workflow)
    if args.list:
        for t in tasks:
            print(f"{t['task_id']:40s} {t.get('workflow'):9s} "
                  f"{t.get('difficulty'):7s} -> {t.get('expect_pipeline')}")
        return
    if not tasks:
        print("No matching tasks."); return

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_dir = os.path.join(RUNS_DIR, ts)
    for sub in ("raw", "grading"):
        os.makedirs(os.path.join(run_dir, sub), exist_ok=True)

    eval_db_path = os.path.join(run_dir, "eval.db")
    initialize_db(eval_db_path)
    db = DatabaseManager(eval_db_path)
    seed_risk_rules(db)

    backend = "claude-sdk" if config.USE_CLAUDE_CODE else "openai"
    print(f"[eval] run {ts} | backend={backend} "
          f"| smart={config.SMART_MODEL} fast={config.FAST_MODEL} "
          f"| {len(tasks)} task(s)\n")

    rows = []
    for i, spec in enumerate(tasks, 1):
        tid = spec["task_id"]
        print(f"[{i}/{len(tasks)}] {tid} ...", flush=True)
        signals, side_effects, err = run_one(spec, db, run_dir)
        status = signals.get("terminal_status")
        flag = " ⚠️SIDE-EFFECT" if side_effects else ""
        flag += " ⚠️ERROR" if err else ""
        print(f"        status={status} routed={signals.get('routed_pipeline')} "
              f"wall={signals.get('wall_seconds')}s "
              f"tok={signals.get('output_tokens')}{flag}")
        rows.append((spec, signals, side_effects, err))

    # SUMMARY.md
    lines = [f"# Eval run {ts}", "",
             f"backend=**{backend}** smart=`{config.SMART_MODEL}` "
             f"fast=`{config.FAST_MODEL}`", "",
             "| Task | Workflow | Expected → Routed | Status | Retries/Debug | "
             "Out-tokens | Wall(s) | Side-effects |",
             "|------|----------|-------------------|--------|--------------|"
             "-----------|---------|--------------|"]
    for spec, sig, se, err in rows:
        exp, routed = spec.get("expect_pipeline"), sig.get("routed_pipeline")
        mism = "" if (exp is None or exp == routed) else " ⚠️"
        lines.append(
            f"| `{spec['task_id']}` | {spec.get('workflow')} | "
            f"{exp} → {routed}{mism} | {sig.get('terminal_status')} | "
            f"{sig.get('retry_count')}/{sig.get('debug_count')} | "
            f"{sig.get('output_tokens')} | {sig.get('wall_seconds')} | "
            f"{'⚠️ ' + ','.join(se) if se else 'none'} |")
    lines += ["", "## Next step",
              "Grade each packet in `grading/`, then Claude synthesizes "
              "`eval/FINDINGS.md` from your grades."]
    with open(os.path.join(run_dir, "SUMMARY.md"), "w") as f:
        f.write("\n".join(lines) + "\n")

    print(f"\n[eval] done → {run_dir}")
    print(f"[eval] grade the packets in {os.path.join(run_dir, 'grading')}/")


if __name__ == "__main__":
    main()
