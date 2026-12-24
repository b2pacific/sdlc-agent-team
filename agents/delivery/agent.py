"""Delivery (Phase 3): push the agent branch, open a DRAFT PR, watch CI.

The last stage of the code pipelines, opt-in per task (see
``orchestrator.skip_predicates.delivery_requested``) because pushing and opening
a pull request are externally visible.

Hard rules, enforced here in code rather than by prompt:
- never merge; PRs are always opened as drafts;
- never force-push (plain ``git push``; a rejected push is an error);
- never push the repository's default branch, or a detached HEAD.

CI: the stage waits for the PR's checks. A failure returns
``ci_status="failed"`` with the failing logs; the ``delivery_ci_failed``
predicate sends that back to the coding agent, whose fix commits are pushed to
the same branch on the next pass (bounded by DELIVERY_MAX_CI_FIXES). Push or PR
errors return ``status="error"``: permissions/credentials are for a human.

This is the only stage that uses credentials, and only through these fixed
commands: local git runs through ``git_manager`` (sandboxed, credential-free);
``git push`` uses ``git_manager._git_env()``; GitHub calls use the ``gh`` CLI
with the configured identity (``GIT_IDENTITY``: your own login, or the bot
token).
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import time

from agents.delivery import followup
from utils.result_types import DeliveryResult
from utils.workspace import resolve_task_workspace

logger = logging.getLogger(__name__)

_GH_REMOTE = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https://(?:[^@/]+@)?github\.com/)"
    r"(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$"
)
_RUN_ID = re.compile(r"/actions/runs/(\d+)")
_PROTECTED = {"main", "master", "HEAD", ""}


def parse_github_remote(url: str) -> tuple[str, str] | None:
    m = _GH_REMOTE.match((url or "").strip())
    return (m.group("owner"), m.group("repo")) if m else None


_DIRECTIVE = re.compile(r"(?i)^\s*(pipeline type|deliver)\s*:")


def _task_text(task: dict) -> str:
    """The task description without control lines (Pipeline type:, Deliver:)."""
    return "\n".join(ln for ln in (task.get("description") or "").splitlines()
                     if not _DIRECTIVE.match(ln)).strip()


def _pr_title(task: dict, limit: int = 72) -> str:
    lines = [ln.strip() for ln in _task_text(task).splitlines() if ln.strip()]
    title = lines[0] if lines else f"Agent task {task.get('task_id')}"
    title = re.split(r"(?<=[.!?])\s", title, maxsplit=1)[0].rstrip(".")
    if len(title) <= limit:
        return title
    cut = title[:limit - 1].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "…"


class DeliveryAgent:
    def __init__(self, db=None, gh=None, sleep=time.sleep, clock=time.monotonic):
        self._db = db
        self._gh_impl = gh          # injectable for tests: (args) -> CompletedProcess
        self._sleep = sleep
        self._clock = clock

    # ------------------------------------------------------------------ io
    def _gh(self, args: list[str]) -> subprocess.CompletedProcess:
        if self._gh_impl is not None:
            return self._gh_impl(args)
        from utils.github_client import get_github_client
        env = get_github_client()._build_gh_env()
        env["GH_PROMPT_DISABLED"] = "1"
        return subprocess.run(["gh"] + args, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=env, timeout=120)

    @staticmethod
    def _git_local(args: list[str], cwd: str) -> subprocess.CompletedProcess:
        from agents.coding.git_manager import _run
        return _run(["git"] + args, cwd=cwd)

    @staticmethod
    def _git_push(remote: str, branch: str, cwd: str) -> subprocess.CompletedProcess:
        """Credentialed push. No force flags, ever; explicit refspec."""
        from agents.coding.git_manager import _git_env
        argv = ["git", "push", "--set-upstream", remote, f"HEAD:refs/heads/{branch}"]
        try:
            return subprocess.run(argv, cwd=cwd, env=_git_env(), capture_output=True,
                                  text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(argv, 124, "", "git push timed out")

    # ------------------------------------------------------------------ run
    def run(self, task: dict, qa_summary: dict | None = None,
            verifier_summary: dict | None = None, db=None) -> DeliveryResult:
        if db is not None:
            self._db = db
        task_id = task["task_id"]
        workspace, is_external = resolve_task_workspace(task)

        remote_url = self._git_local(["remote", "get-url", "origin"], workspace)
        gh_repo = parse_github_remote(remote_url.stdout) if remote_url.returncode == 0 else None
        if not gh_repo:
            reason = ("the workspace has no GitHub 'origin' remote"
                      + ("" if is_external else " (internal task workspaces are local-only)"))
            logger.info(f"[{task_id}] delivery skipped: {reason}")
            return DeliveryResult(status="skipped", summary=f"Not delivered: {reason}.")
        owner, repo = gh_repo
        full = f"{owner}/{repo}"

        branch = self._git_local(["rev-parse", "--abbrev-ref", "HEAD"], workspace).stdout.strip()
        default = self._default_branch(full)
        if not default:
            # Guessing "main" would let a push land on a differently named
            # default branch (e.g. develop) whenever `gh` is not logged in.
            return DeliveryResult(
                status="error", remote_repo=full, branch=branch,
                error=f"Could not read the default branch of {full} with `gh` "
                      f"(is `gh` logged in?); refusing to push without knowing it.",
            )
        if branch in _PROTECTED or branch == default:
            return DeliveryResult(
                status="error", remote_repo=full, branch=branch,
                error=f"Refusing to deliver from branch {branch!r}: agents only push "
                      f"their own agent branch, never {default!r} or a detached HEAD.",
            )

        known = followup.info(task)
        if known.get("number") and known.get("repo") == full:
            state = self._gh(["pr", "view", str(known["number"]), "--repo", full,
                              "--json", "state", "--jq", ".state"])
            if state.returncode == 0 and state.stdout.strip() in ("MERGED", "CLOSED"):
                # A person ended this PR: don't push to it or open another one.
                return DeliveryResult(
                    status="skipped", remote_repo=full, branch=branch, pr_url=known["url"],
                    pr_number=known["number"],
                    summary=f"Not delivered: {known['url']} is already {state.stdout.strip().lower()}.")

        warnings: list[str] = []
        dirty = self._git_local(["status", "--porcelain"], workspace)
        if dirty.returncode == 0 and dirty.stdout.strip():
            from agents.coding.git_manager import commit_changes
            commit_changes(task_id, workspace, branch_name=branch,
                           task_description=task.get("description", ""))
            warnings.append("Committed uncommitted workspace changes before pushing.")

        blocked = self._secrets_in(workspace)
        if blocked:
            logger.error(f"[{task_id}] {blocked}")
            from utils import notify
            notify.human_needed(task_id, blocked, "was not pushed")
            return DeliveryResult(status="error", remote_repo=full, branch=branch,
                                  error=blocked, warnings=warnings)

        head_owner, push_error = self._push(full, owner, repo, branch, workspace,
                                            remote_url.stdout.strip())
        if push_error:
            return DeliveryResult(status="error", remote_repo=full, branch=branch,
                                  error=push_error, warnings=warnings)
        head = branch if head_owner == owner else f"{head_owner}:{branch}"

        pr_url, pr_number, pr_error = self._ensure_draft_pr(
            task, full, default, head, branch, workspace, qa_summary, verifier_summary,
        )
        if pr_error:
            return DeliveryResult(status="error", remote_repo=full, branch=branch,
                                  error=pr_error, warnings=warnings)

        followup.record(self._db, task_id, full, pr_number, pr_url)
        ci_status, failures = self._watch_ci(task_id, full, pr_number)
        summary = {
            "passed": "CI passed.", "none": "No CI checks are configured.",
            "timeout": "CI did not finish before the delivery timeout.",
            "failed": f"CI failed: {', '.join(f['name'] for f in failures)}.",
        }[ci_status]
        status = "ci_failed" if ci_status == "failed" else "delivered"
        logger.info(f"[{task_id}] delivery: {pr_url} ci={ci_status}")
        return DeliveryResult(
            status=status, remote_repo=full, branch=branch, pr_url=pr_url,
            pr_number=pr_number, ci_status=ci_status, ci_failures=failures,
            summary=f"Draft PR {pr_url} — {summary}", warnings=warnings,
            error=self._ci_error(pr_url, failures) if failures else "",
        )

    # ------------------------------------------------------------------ steps
    def _default_branch(self, full: str) -> str | None:
        r = self._gh(["repo", "view", full, "--json", "defaultBranchRef",
                      "--jq", ".defaultBranchRef.name"])
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None

    @staticmethod
    def _secrets_in(workspace: str) -> str:
        """Why this branch must not be pushed, or "" when no secret was found in it."""
        from utils import secret_scan
        try:
            # The last two are what a follow-up round fetched from GitHub.
            found = secret_scan.scan_unpublished(
                workspace, ("refs/remotes/origin", followup._PR_REF, followup._BASE_REF))
        except secret_scan.ScanError as e:
            return f"Not pushed: could not check the commits for secrets ({e})."
        if not found:
            return ""
        more = f" and {len(found) - 10} more" if len(found) > 10 else ""
        return ("Not pushed, because the commits seem to contain secrets: "
                + "; ".join(map(str, found[:10])) + more
                + ". Removing them in a new commit isn't enough: they would stay in the history. "
                  "If a finding is harmless, add its id to SECRET_SCAN_ALLOW.")

    def _push(self, full, owner, repo, branch, workspace, origin_url):
        """Push to origin; fall back to the user's fork when origin rejects us."""
        r = self._git_push("origin", branch, workspace)
        if r.returncode == 0:
            return owner, None
        err = (r.stderr or r.stdout).strip()
        from config import GITHUB_USERNAME
        denied = re.search(r"denied|403|permission|not allowed|protected", err, re.I)
        if not (denied and GITHUB_USERNAME and GITHUB_USERNAME.lower() != owner.lower()):
            return None, f"git push to {full} failed: {err[-800:]}"
        fork = self._gh(["repo", "fork", full, "--clone=false", "--remote=false"])
        if fork.returncode != 0 and "already exists" not in (fork.stderr + fork.stdout):
            return None, f"push denied and forking {full} failed: {(fork.stderr or fork.stdout)[-400:]}"
        fork_url = (f"git@github.com:{GITHUB_USERNAME}/{repo}.git"
                    if origin_url.startswith(("git@", "ssh://"))
                    else f"https://github.com/{GITHUB_USERNAME}/{repo}.git")
        r2 = self._git_push(fork_url, branch, workspace)
        if r2.returncode != 0:
            return None, f"push to fork {GITHUB_USERNAME}/{repo} failed: {(r2.stderr or r2.stdout)[-800:]}"
        return GITHUB_USERNAME, None

    def _ensure_draft_pr(self, task, full, base, head, branch, workspace, qa, ver):
        existing = self._gh(["pr", "list", "--repo", full, "--head", branch,
                             "--state", "open", "--json", "number,url"])
        if existing.returncode == 0:
            try:
                prs = json.loads(existing.stdout or "[]")
            except ValueError:
                prs = []
            if prs:
                return prs[0]["url"], int(prs[0]["number"]), None
        from utils.secret_scan import redact
        body = redact(self._pr_body(task, workspace, qa, ver, base_branch=base))
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                         encoding="utf-8") as f:
            f.write(body)
            body_file = f.name
        try:
            r = self._gh(["pr", "create", "--repo", full, "--draft", "--base", base,
                          "--head", head, "--title", redact(_pr_title(task)),
                          "--body-file", body_file])
        finally:
            os.unlink(body_file)
        if r.returncode != 0:
            return "", 0, f"opening the draft PR failed: {(r.stderr or r.stdout)[-800:]}"
        url = (r.stdout.strip().splitlines() or [""])[-1].strip()
        m = re.search(r"/pull/(\d+)", url)
        return url, int(m.group(1)) if m else 0, None

    def _pr_body(self, task, workspace, qa, ver, base_branch: str = "main") -> str:
        from config import NOTIFY_SENDER_NAME
        # Only what this branch adds: since the recorded starting commit, else
        # relative to the PR's target branch (never just "the last N commits",
        # which would list the base branch's own history).
        log = None
        for rev in (task.get("original_commit"), f"origin/{base_branch}"):
            if not rev:
                continue
            r = self._git_local(["log", "--no-decorate", "--format=- %s", f"{rev}..HEAD"],
                                workspace)
            if r.returncode == 0:
                log = r.stdout.strip()
                break
        parts = ["## Task", _task_text(task)[:3000], "",
                 "## Changes", log or "- (see commits)", "", "## Verification"]
        if qa:
            parts.append(f"- QA: **{qa.get('overall_status', '?')}** — {str(qa.get('summary', ''))[:400]}")
        if ver:
            parts.append(f"- Verifier: **{ver.get('verdict', '?')}** — {str(ver.get('summary', ''))[:400]}")
        checks = (task.get("metadata_json") or {}).get("repo_checks") if isinstance(
            task.get("metadata_json"), dict) else ""
        if self._db is not None:        # the task dict may be from before the checks ran
            try:
                checks = (self._db.get_task_metadata(task["task_id"]) or {}).get("repo_checks")
            except Exception as e:  # noqa: BLE001
                logger.debug(f"could not read the check results: {e}")
        if checks:
            parts.append(f"- The repository's own checks: {checks[:800]}")
        if not qa and not ver:
            parts.append("- No QA/verifier results were recorded for this run.")
        try:
            from utils import decider
            decisions = decider.decisions_for(self._db, task["task_id"]) if self._db else []
        except Exception:
            decisions = []
        made = [d for d in decisions if d.get("decision") == "answer"]
        if made:
            parts += ["", "## Decisions made without a human",
                      "Review these assumptions before merging:"]
            parts += [f"- **{d.get('stage')}**: {d.get('answer', '')[:300]}"
                      + (f" _(assumption: {d['assumption'][:200]})_" if d.get("assumption") else "")
                      for d in made]
        parts += ["", "---",
                  f"Opened as a **draft** by {NOTIFY_SENDER_NAME} (task `{task['task_id']}`). "
                  "It will not be merged automatically."]
        return "\n".join(parts)

    def _watch_ci(self, task_id: str, full: str, number: int) -> tuple[str, list]:
        from config import (DELIVERY_CI_POLL_SEC, DELIVERY_CI_TIMEOUT_SEC,
                            DELIVERY_NO_CI_GRACE_SEC)
        from utils.stage_context import is_cancelled
        start = self._clock()
        while True:
            elapsed = self._clock() - start
            r = self._gh(["pr", "checks", str(number), "--repo", full,
                          "--json", "name,state,bucket,link"])
            try:
                checks = json.loads(r.stdout) if r.stdout.strip() else []
            except ValueError:
                checks = []
            if checks and all(c.get("bucket") not in ("pending", None) for c in checks):
                failed = [c for c in checks if c.get("bucket") in ("fail", "cancel")]
                if not failed:
                    return "passed", []
                return "failed", self._failure_logs(full, failed)
            if not checks and elapsed >= DELIVERY_NO_CI_GRACE_SEC:
                return "none", []
            if elapsed >= DELIVERY_CI_TIMEOUT_SEC or is_cancelled():
                return "timeout", []
            self._sleep(DELIVERY_CI_POLL_SEC)

    def _failure_logs(self, full: str, failed: list) -> list:
        out, seen_runs = [], set()
        for c in failed:
            link = c.get("link", "")
            entry = {"name": c.get("name", "?"), "link": link, "log_tail": ""}
            m = _RUN_ID.search(link)
            if m and m.group(1) not in seen_runs:
                seen_runs.add(m.group(1))
                log = self._gh(["run", "view", m.group(1), "--repo", full, "--log-failed"])
                entry["log_tail"] = (log.stdout or log.stderr or "")[-3000:]
            out.append(entry)
        return out

    @staticmethod
    def _ci_error(pr_url: str, failures: list) -> str:
        parts = [f"CI FAILED on the draft PR {pr_url}. Fix the code so these checks "
                 f"pass; your commits will be pushed to the same branch."]
        for f in failures:
            parts.append(f"\n### {f['name']}\n{f.get('log_tail') or '(no log available)'}")
        return "\n".join(parts)[:6000]
