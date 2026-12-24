#!/usr/bin/env python3
"""Live test of the pull request follow-up against real GitHub, with real models.

Uses the private test repository of eval/delivery_live.py. `main` is never pushed to: for
the conflict, the PR is pointed at a temporary base branch.

1. a task is delivered as a draft PR;
2. a "thanks" comment must not start a round;
3. a comment on a line asks for a change: it must arrive in the same PR;
4. the base branch changes the same lines: the conflict must be resolved in the PR;
5. the PR is closed: it must no longer be watched. The branches are deleted.

    python eval/pr_followup_live.py            # about 4 minutes; exit 1 on a failed check

Everything is posted with the configured GitHub login.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eval.delivery_live import DEFAULT_REPO, gh, gh_json  # noqa: E402

TASK = ("Add a `power(base, exp)` function to calc.py that returns base to the power of exp "
        "for whole numbers exp >= 0, with pytest tests.\nPipeline type: build_and_test\nDeliver: pr")


def main() -> int:
    repo = os.getenv("DELIVERY_TEST_REPO", DEFAULT_REPO)
    import config
    config.DELIVERY_NO_CI_GRACE_SEC, config.PR_FOLLOWUP_QUIET_SEC = 5, 0
    from db.manager import DatabaseManager
    from db.schema import initialize_db
    from main import seed_risk_rules
    from orchestrator.orchestrator import Orchestrator
    results = []

    def check(name, ok, detail=""):
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  -- {str(detail)[:600]}" if not ok else ""), flush=True)

    def must(*args):
        r = gh(*args)
        if r.returncode != 0:
            raise RuntimeError(f"gh {' '.join(args[:4])}: {r.stderr.strip()}")
        return r.stdout.strip()

    def file(name, ref):
        return base64.b64decode(gh_json("api", f"repos/{repo}/contents/{name}?ref={ref}")["content"]).decode()

    def head(ref):
        return must("api", f"repos/{repo}/commits/{ref}", "--jq", ".sha")

    tmp, stamp = tempfile.mkdtemp(prefix="followup-live-"), time.strftime("%Y%m%d%H%M%S")
    ws, tid, base = os.path.join(tmp, "repo"), f"follow_live_{stamp}", f"live-base-{stamp}"
    must("repo", "clone", repo, ws)
    initialize_db(os.path.join(tmp, "d.db"))
    db = DatabaseManager(os.path.join(tmp, "d.db"))
    seed_risk_rules(db)
    orch = Orchestrator(db)
    main_before, number, branch = head("main"), 0, ""

    def round_(name):
        for _ in range(12):     # GitHub needs a moment to notice comments and conflicts
            if orch._run_pr_sweep():
                break
            time.sleep(3)
        else:
            check(f"{name}: a round starts", False)
            return
        t = time.time()
        orch._run_pipeline(tid)
        task = db.get_task(tid)
        check(f"{name}: the round succeeds", task["status"] == "qa_passed", task["last_error"])
        print(f"  {time.time() - t:.0f}s, ${db.get_task_metadata(tid).get('cost_usd_total', 0):.2f} so far", flush=True)
    try:
        db.create_task(tid, TASK, workspace_path=ws, metadata={"deliver": True})
        orch._run_pipeline(tid)
        task = db.get_task(tid)
        pr = db.get_task_metadata(tid).get("pull_request") or {}
        number, branch = pr.get("number", 0), task["agent_branch"]
        check("a draft PR is open and remembered", task["status"] == "qa_passed" and number, task["last_error"])
        if not number:
            return 1

        must("pr", "comment", str(number), "--repo", repo, "--body", "Thanks, nice and small!")
        time.sleep(3)
        check("thanks doesn't start a round", orch._run_pr_sweep() == [] and pr != {})

        first = head(branch)
        line = next(i for i, t in enumerate(file("calc.py", branch).splitlines(), 1) if "def power" in t)
        must("api", f"repos/{repo}/pulls/{number}/comments", "-f", f"commit_id={first}", "-f", "path=calc.py",
             "-F", f"line={line}", "-f", "side=RIGHT", "-f",
             "body=Please raise ValueError with the message 'exp must not be negative' when exp is below 0, "
             "and add a test for it.")
        round_("comment")
        check("comment: the change is in the PR", "exp must not be negative" in file("calc.py", branch))
        compare = gh_json("api", f"repos/{repo}/compare/{first}...{branch}")
        check("comment: added on top, nothing rewritten", compare["status"] == "ahead", compare["status"])

        # The base branch now changes the end of calc.py too.
        must("api", f"repos/{repo}/git/refs", "-f", f"ref=refs/heads/{base}", "-f", f"sha={main_before}")
        old = gh_json("api", f"repos/{repo}/contents/calc.py?ref={base}")
        new = file("calc.py", base).rstrip("\n") + "\n\n\ndef negate(a):\n    \"\"\"Return -a.\"\"\"\n    return -a\n"
        must("api", "-X", "PUT", f"repos/{repo}/contents/calc.py", "-f", "message=feat: add negate",
             "-f", f"content={base64.b64encode(new.encode()).decode()}", "-f", f"branch={base}", "-f", f"sha={old['sha']}")
        must("pr", "edit", str(number), "--repo", repo, "--base", base)
        round_("conflict")
        code = file("calc.py", branch)
        check("conflict: both sides are kept, no markers",
              "def negate" in code and "exp must not be negative" in code and "<<<<" not in code and ">>>>" not in code, code)
        for _ in range(10):
            view = gh_json("pr", "view", str(number), "--repo", repo, "--json", "mergeable,isDraft,state,files,comments")
            if view["mergeable"] != "UNKNOWN":
                break
            time.sleep(3)
        check("conflict: GitHub can merge the PR again", view["mergeable"] == "MERGEABLE", view["mergeable"])
        check("still one open draft PR", view["isDraft"] and view["state"] == "OPEN" and len(
            gh_json("pr", "list", "--repo", repo, "--head", branch, "--state", "all", "--json", "number")) == 1)
        names = [f["path"] for f in view["files"]]
        check("no leftover files in the PR", all(n == "calc.py" or "test" in n for n in names)
              and not any("oracle" in n for n in names), names)
        check("the team posted no comments", len(view["comments"]) == 1, view["comments"])
        check("nothing more to do", orch._run_pr_sweep() == [])
    finally:
        if number:
            gh("pr", "close", str(number), "--repo", repo)
            check("a closed PR is no longer watched", orch._run_pr_sweep() == []
                  and db.get_task_metadata(tid)["pull_request"]["open"] is False)
        for b in filter(None, (branch if number else "", base)):
            gh("api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{b}")
        check("main untouched", head("main") == main_before)
        print(json.dumps({"pr": number, "rounds": (db.get_task_metadata(tid).get("pull_request") or {}).get("rounds")},
                         indent=1)[:3000])
    print(f"\n{sum(map(bool, results))}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
