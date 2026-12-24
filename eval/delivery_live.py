#!/usr/bin/env python3
"""Live end-to-end test of the delivery stage against a real GitHub repo.

Uses the dedicated private test repository (see eval/RUNBOOK.md §9):

    b2pacific/sdlc-agent-delivery-test   (private; default branch `main`)
    baseline: calc.py with add(a, b), test_calc.py, README.md, .gitignore — no CI

What it does, with real LLM calls through the real pipeline:

1. clones the repo fresh into a temp dir (so runs never share state);
2. runs a build_and_test task with delivery enabled ("Deliver: pr");
3. checks on GitHub (not via the agent's own report): the PR is an open
   DRAFT against `main`, from the agent branch, contains no verifier oracle
   files, and `main` was not touched;
4. re-runs delivery and checks the same PR is reused;
5. checks that delivering from `main` is refused without pushing;
6. cleans up what it created (closes the PR, deletes the agent branch)
   unless --keep is given. The repository's baseline is never modified.

The repo has no CI, so CI should be reported as "none". The CI-failure loop
is covered by unit tests (tests/test_delivery.py), not here.

    python eval/delivery_live.py            # exit 1 on any failed check
    python eval/delivery_live.py --keep     # leave the PR open to inspect
    DELIVERY_TEST_REPO=owner/name python eval/delivery_live.py

Costs roughly $1 of LLM credit per run. Needs `gh` authenticated with push
access to the repo and the configured LLM backend (USE_CLAUDE_CODE / keys).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DEFAULT_REPO = "b2pacific/sdlc-agent-delivery-test"
BASELINE_MAIN_HEAD_MESSAGE = "Initial calculator"
TASK = ("Add a `multiply(a, b)` function to calc.py that returns the product, with "
        "pytest tests covering positive numbers, zero and negative numbers.\n"
        "Pipeline type: build_and_test\nDeliver: pr")


def gh(*args: str) -> subprocess.CompletedProcess:
    # Same identity rules as the delivery agent: in GIT_IDENTITY=user mode the
    # keyring login is used, and GITHUB_TOKEN/GH_TOKEN from .env are ignored (a
    # stale token there otherwise makes every call fail with HTTP 401).
    from utils.github_client import get_github_client
    env = get_github_client()._build_gh_env()
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120, env=env)


def gh_json(*args: str):
    r = gh(*args)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return json.loads(r.stdout or "null")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="leave the PR and branch for inspection")
    ap.add_argument("--repo", default=os.getenv("DELIVERY_TEST_REPO", DEFAULT_REPO))
    args = ap.parse_args()
    repo = args.repo

    os.environ.setdefault("DELIVERY_NO_CI_GRACE_SEC", "30")
    import config
    config.DELIVERY_NO_CI_GRACE_SEC = int(os.environ["DELIVERY_NO_CI_GRACE_SEC"])
    from db.schema import initialize_db
    from db.manager import DatabaseManager
    from main import seed_risk_rules
    from orchestrator.orchestrator import Orchestrator
    from agents.delivery.agent import DeliveryAgent

    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  -- {detail}" if detail and not ok else ""),
              flush=True)

    main_before = gh_json("api", f"repos/{repo}/commits/main", "-q", "{sha: .sha}")["sha"]
    tmp = tempfile.mkdtemp(prefix="delivery-live-")
    ws = os.path.join(tmp, "repo")
    clone = gh("repo", "clone", repo, ws)
    if clone.returncode != 0:
        print(f"cannot clone {repo}: {clone.stderr.strip()}")
        return 1

    task_id = f"deliv_live_{time.strftime('%Y%m%d%H%M%S')}"
    dbp = os.path.join(tmp, "d.db")
    initialize_db(dbp)
    db = DatabaseManager(dbp)
    seed_risk_rules(db)
    orch = Orchestrator(db)
    db.create_task(task_id, TASK, workspace_path=ws, metadata={"deliver": True})
    t0 = time.time()
    orch._run_pipeline(task_id)
    task = db.get_task(task_id)
    out = json.load(open(os.path.join(config.OUTPUTS_DIR, f"{task_id}.json")))
    res = out.get("result") or {}
    print(f"pipeline finished in {time.time() - t0:.0f}s: status={task['status']}", flush=True)

    check("pipeline reached qa_passed", task["status"] == "qa_passed", task.get("last_error") or "")
    check("verifier verified", (out.get("verification") or {}).get("verdict") == "verified",
          json.dumps(out.get("verification"))[:300])
    check("delivery delivered (CI: none)",
          res.get("status") == "delivered" and res.get("ci_status") == "none", json.dumps(res)[:300])
    pr_number = res.get("pr_number") or 0
    branch = res.get("branch") or ""

    try:
        pr = gh_json("pr", "view", str(pr_number), "--repo", repo, "--json",
                     "isDraft,state,headRefName,baseRefName,title,files,body")
    except Exception as e:  # noqa: BLE001
        pr = {}
        check("PR visible on GitHub", False, str(e))
    if pr:
        files = [f["path"] for f in pr.get("files", [])]
        check("PR is an open draft", pr["isDraft"] and pr["state"] == "OPEN", str(pr.get("state")))
        check("PR base is main, head is the agent branch",
              pr["baseRefName"] == "main" and pr["headRefName"] == branch != "main",
              f"{pr['headRefName']} -> {pr['baseRefName']}")
        check("no verifier oracle files in the PR",
              not any(os.path.basename(f).startswith("verify_oracle") for f in files), str(files))
        check("PR title has no truncation artefacts",
              len(pr["title"]) <= 72 and not pr["title"].endswith(" "), pr["title"])
        check("PR body has no control lines", "Deliver: pr" not in pr["body"].split("## Changes")[0])
    main_after = gh_json("api", f"repos/{repo}/commits/main", "-q", "{sha: .sha}")["sha"]
    check("main untouched", main_after == main_before, f"{main_before[:8]} -> {main_after[:8]}")

    rerun = DeliveryAgent().run(task)
    check("re-run reuses the same PR", rerun.pr_number == pr_number and pr_number > 0,
          f"{rerun.status} #{rerun.pr_number}")
    prs = gh_json("pr", "list", "--repo", repo, "--head", branch, "--state", "all", "--json", "number")
    check("exactly one PR for the branch", len(prs) == 1, str(prs))

    subprocess.run(["git", "checkout", "-q", "main"], cwd=task["workspace_path"], check=True)
    refused = DeliveryAgent().run(task)
    check("delivering from main is refused", refused.status == "error" and "Refusing" in refused.error,
          refused.error[:200])

    if not args.keep and pr_number:
        gh("pr", "close", str(pr_number), "--repo", repo, "--delete-branch",
           "--comment", "Closed by eval/delivery_live.py cleanup.")
        print(f"cleanup: closed PR #{pr_number} and deleted branch {branch}")
    elif pr_number:
        print(f"kept: https://github.com/{repo}/pull/{pr_number}")

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
