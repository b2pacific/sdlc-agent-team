"""Follow up on pull requests the team opened: review comments and merge conflicts.

A periodic sweep (``Orchestrator._check_pull_requests``, opt-in with
PR_FOLLOWUP_ENABLED) looks at the open PR of every delivered task. When someone asks
for a change, or the PR conflicts with its base branch, the task is queued again at its
coding stage, in the same clone and on the same branch. QA, the verifier and delivery
then run as usual, and the new commits are pushed to the same PR.

Hard rules, in code:
- only comments by people with write access to the repository, or listed for it in
  PR_FOLLOWUP_TRUSTED, count: anyone can comment on a public PR, and these comments
  become instructions for the agents;
- nothing is posted, merged into the base branch or force-pushed. Conflicts are
  resolved by merging the base branch into the PR's branch;
- at most PR_FOLLOWUP_MAX_ROUNDS rounds per PR, each with its own cost ceiling.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from datetime import datetime, timezone

from utils import checkout
from utils.task_status import FAILURE_TERMINAL_STATUSES, SUCCESS_TERMINAL_STATUSES

logger = logging.getLogger(__name__)

META_KEY = "pull_request"
_MAX_COMMENT = 2_000
_MAX_REQUEST = 12_000
_PR_REF, _BASE_REF = "refs/handoff/pr", "refs/handoff/base"
# A cancelled task stays cancelled; one waiting for a human answer is left to them.
_WATCHED = sorted({str(s.value) for s in
                   SUCCESS_TERMINAL_STATUSES | FAILURE_TERMINAL_STATUSES} - {"cancelled"})

_TRIAGE_PROMPT = """You read new comments on a pull request that a software team opened. \
Decide whether they ask the team to change something in the pull request (code, tests, \
docs). Thanks, approval, status updates, questions that need only an answer, and remarks \
meant for someone else don't. When in doubt, say true.
Return STRICT JSON only: {"change_requested": true|false, "reason": "<short>"}"""


class FollowupError(RuntimeError):
    """This PR can't be handled right now."""


_REPO = re.compile(r"[\w.-]+/[\w.-]+")
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def listed_reviewers(setting: str, repo: str) -> set[str]:
    """Lower-case logins listed for *repo* in ``owner/repo: alice bob; other/repo: carol``.
    Anything unclear is left out with a warning: no wildcards, no entry for every repo."""
    found = set()
    for entry in filter(None, (e.strip() for e in setting.split(";"))):
        name, colon, people = entry.partition(":")
        if not colon or not _REPO.fullmatch(name.strip()):
            logger.warning(f"PR_FOLLOWUP_TRUSTED: ignoring {entry!r}, expected 'owner/repo: user user'")
            continue
        if name.strip().lower() != repo.lower():
            continue
        for person in re.split(r"[\s,]+", people.strip()):
            person = person.removeprefix("@")
            if _LOGIN.fullmatch(person):
                found.add(person.lower())
            elif person:
                logger.warning(f"PR_FOLLOWUP_TRUSTED: ignoring {person!r}, not a GitHub user name")
    return found


def record(db, task_id: str, repo: str, number: int, url: str) -> None:
    """Remember the PR a task opened, so that later comments find the task."""
    if db is None or not number:
        return
    try:
        meta = db.get_task_metadata(task_id) or {}
        meta[META_KEY] = {**(meta.get(META_KEY) or {}), "repo": repo, "number": number,
                          "url": url, "open": True}
        db.set_task_metadata(task_id, meta)
    except Exception as e:  # noqa: BLE001 — the PR is open; don't fail the delivery
        logger.warning(f"[{task_id}] could not remember {url}: {e}")


def info(task: dict | None) -> dict:
    meta = (task or {}).get("metadata_json")
    found = meta.get(META_KEY) if isinstance(meta, dict) else None
    return found if isinstance(found, dict) else {}


def notes_for(task: dict | None) -> list[str]:
    """What people asked for on the task's PR. Every stage gets it, not only coding:
    otherwise QA or the verifier would reject a requested change as breaking the task."""
    pr = info(task)
    rounds = pr.get("rounds") or []
    if not rounds:
        return []
    notes = []
    if any(r.get("request") for r in rounds[:-1]):
        earlier = "\n\n".join(r["request"] for r in rounds[:-1] if r.get("request"))
        notes.append("Asked for earlier on this task's pull request and already done. "
                     f"Don't undo it:\n{earlier[-_MAX_REQUEST:]}")
    now = rounds[-1]
    lines = [f"This task's work is finished and in the open pull request {pr.get('url')}. "
             "Change only what is needed for the points below; keep everything else."]
    if now.get("request"):
        lines.append("Reviewers the user trusts commented on it. Do what they "
                     "ask, also where it differs from the original task. Change nothing for "
                     f"questions and remarks:\n{now['request']}")
    if now.get("base"):
        clashes = now.get("clashes") or []
        lines.append(
            f"The branch {now['base']} was merged in, because the pull request conflicted with "
            "it. " + ("Both sides changed these files; resolve them first, keep what each side "
                      "needs and remove any <<<<<<< / ======= / >>>>>>> markers: "
                      + ", ".join(clashes) if clashes else "There were no conflicts left.")
            + " Make sure the task's work still fits the new code.")
    elif now.get("clashes"):
        lines.append("Commits pushed to the pull request by someone else were merged in. Resolve "
                     "the conflict markers first, in: " + ", ".join(now["clashes"]))
    notes.append("\n\n".join(lines))
    return notes


class PRFollowup:
    def __init__(self, db, gh=None, now=lambda: datetime.now(timezone.utc), charge=None):
        from agents.delivery.agent import DeliveryAgent
        self._db = db
        self._gh = DeliveryAgent(db, gh=gh)._gh
        self._now = now
        self._charge = charge       # context manager (task_id, agent): adds LLM cost to the task

    def sweep(self, busy=lambda task_id: False) -> list[str]:
        """Check every watched PR; returns the tasks that were queued again."""
        queued = []
        for task_id in self._db.get_tasks_with_open_pr(META_KEY, _WATCHED):
            if busy(task_id):
                continue
            try:
                if self._check(task_id):
                    queued.append(task_id)
            except (FollowupError, OSError, RuntimeError, ValueError,
                    subprocess.TimeoutExpired) as e:
                logger.warning(f"[{task_id}] could not follow up on its pull request: {e}")
        return queued

    # ------------------------------------------------------------------ one PR
    def _check(self, task_id: str) -> bool:
        from config import PR_FOLLOWUP_MAX_ROUNDS, PR_FOLLOWUP_QUIET_SEC
        task = self._db.get_task(task_id)
        pr, clone = info(task), checkout.info(task)
        view = json.loads(self._api("pr", "view", str(pr["number"]), "--repo", pr["repo"],
                                    "--json", "state,mergeable,baseRefName"))
        if view.get("state") != "OPEN":
            self._save(task_id, open=False)
            logger.info(f"[{task_id}] {pr['url']} is {str(view.get('state')).lower()}; done watching")
            return False
        if not os.path.isdir(clone.get("path") or ""):
            self._save(task_id, open=False)
            logger.warning(f"[{task_id}] its clone is gone; not following up on {pr['url']}")
            return False

        seen = set(pr.get("seen") or [])
        fresh = [c for c in self._comments(pr["repo"], pr["number"]) if c["key"] not in seen]
        conflict = view.get("mergeable") == "CONFLICTING"
        if not fresh and not conflict:
            return False
        if fresh:
            newest = max(datetime.fromisoformat(c["at"].replace("Z", "+00:00")) for c in fresh)
            if (self._now() - newest).total_seconds() < PR_FOLLOWUP_QUIET_SEC:
                return False        # they may still be writing the next one
        trusted = self._trusted(pr["repo"], {c["user"] for c in fresh if not c["bot"]})
        asked = [c for c in fresh if c["user"] in trusted and not c["bot"]]
        for c in fresh:
            if c not in asked:
                logger.info(f"[{task_id}] ignoring a comment by {c['user']}: "
                            + ("a bot" if c["bot"] else "no known write access to "
                               f"{pr['repo']}, and not in PR_FOLLOWUP_TRUSTED"))
        handled = sorted(seen | {c["key"] for c in fresh})
        if asked and not self._wants_change(task_id, asked):
            asked = []
        if not asked and not conflict:
            self._save(task_id, seen=handled)
            return False

        rounds = list(pr.get("rounds") or [])
        if len(rounds) >= PR_FOLLOWUP_MAX_ROUNDS:
            self._save(task_id, seen=handled, limit_reached=True)
            if not pr.get("limit_reached"):
                from utils import notify
                notify.human_needed(task_id, f"{pr['url']} needs more changes, but the limit of "
                                             f"{PR_FOLLOWUP_MAX_ROUNDS} follow-up rounds is used up.")
            return False

        base = view["baseRefName"]
        clashes, moved_to, head = self._update_clone(clone, pr["number"], base, conflict)
        round_ = {"request": self._format(asked), "base": base if conflict else "",
                  "clashes": clashes, "at": self._now().isoformat()}
        return self._queue(task_id, task["status"], {**pr, "seen": handled,
                                                     "rounds": rounds + [round_]}, moved_to, head)

    def _queue(self, task_id: str, status: str, pr: dict, moved_to: str, head: str) -> bool:
        from utils.escalation import open_cost_window
        with self._db.transact():
            if self._db.get_task(task_id)["status"] != status:
                return False        # someone else changed it meanwhile
            meta = self._db.get_task_metadata(task_id) or {}
            meta[META_KEY] = pr
            meta["start_commit"] = head     # a failed attempt undoes only this round
            self._db.set_task_metadata(task_id, meta)
            open_cost_window(task_id, self._db)
            fields = {"original_commit": moved_to} if moved_to else {}
            self._db.increment_retry(task_id)       # QA then re-runs the tests it wrote before
            self._db.update_task_fields(
                task_id, status="pending", resume_from="coding", dispatched_at=None,
                last_error=None, review_feedback=None, **fields)
        logger.info(f"[{task_id}] follow-up round {len(pr['rounds'])} for {pr['url']}")
        return True

    def _save(self, task_id: str, **changes) -> None:
        meta = self._db.get_task_metadata(task_id) or {}
        meta[META_KEY] = {**(meta.get(META_KEY) or {}), **changes}
        self._db.set_task_metadata(task_id, meta)

    # ------------------------------------------------------------------ GitHub
    def _api(self, *args: str) -> str:
        r = self._gh(list(args))
        if r.returncode != 0:
            raise FollowupError(f"gh {' '.join(args[:3])} failed: {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def _comments(self, repo: str, number: int) -> list[dict]:
        """All comments on the PR: reviews, comments on lines, and the conversation."""
        def fetch(path, jq):
            out = self._api("api", "--paginate", f"repos/{repo}/{path}?per_page=100",
                            "--jq", f".[] | {jq}")
            return [json.loads(line) for line in out.splitlines() if line.strip()]
        who = 'user: (.user.login // ""), bot: (.user.type != "User"), body: (.body // "")'
        reviews = fetch(f"pulls/{number}/reviews",
                        'select(.submitted_at != null and .state != "DISMISSED") | '
                        f'{{key: "review-\\(.id)", at: .submitted_at, state, {who}}}')
        lines = fetch(f"pulls/{number}/comments",
                      f'{{key: "line-\\(.id)", at: .created_at, path, line: (.line // .original_line), '
                      f'hunk: .diff_hunk, reply_to: .in_reply_to_id, {who}}}')
        talk = fetch(f"issues/{number}/comments",
                     f'{{key: "comment-\\(.id)", at: .created_at, {who}}}')
        by_key = {c["key"]: c for c in lines}
        for c in lines:
            c["reply_to"] = by_key.get(f"line-{c.get('reply_to')}")
        return sorted((c for c in reviews + lines + talk if c["body"].strip()),
                      key=lambda c: c["at"])

    def _trusted(self, repo: str, users: set[str]) -> set[str]:
        """Those the user listed for *repo*, and those with write access. GitHub tells the
        latter only to people who can push, so elsewhere only the list counts."""
        import config
        listed = listed_reviewers(config.PR_FOLLOWUP_TRUSTED, repo)
        trusted = {u for u in users if u.lower() in listed}
        for user in sorted(users - trusted - {""}):
            r = self._gh(["api", f"repos/{repo}/collaborators/{user}/permission",
                          "--jq", ".permission"])
            if r.returncode == 0:
                if r.stdout.strip() in ("admin", "write"):
                    trusted.add(user)
            elif not any(code in r.stderr for code in ("HTTP 403", "HTTP 404")):
                raise FollowupError(f"could not check the access of {user}: {r.stderr.strip()[-200:]}")
        return trusted

    def _wants_change(self, task_id: str, comments: list[dict]) -> bool:
        if any(c.get("state") == "CHANGES_REQUESTED" for c in comments):
            return True
        from contextlib import nullcontext
        from utils.llm_client import call_llm
        from utils.llm_parsing import parse_llm_json
        from utils.model_router import model_for
        with self._charge(task_id, "pr_followup") if self._charge else nullcontext():
            try:
                answer = parse_llm_json(call_llm(
                    [{"role": "system", "content": _TRIAGE_PROMPT},
                     {"role": "user", "content": self._format(comments)}],
                    model=model_for("pr_followup"), agent="pr_followup"), source="pr_followup")
                wanted = answer.get("change_requested") is not False
            except Exception as e:  # noqa: BLE001
                from utils import usage_pause
                if usage_pause.is_paused():
                    raise FollowupError("the LLM usage limit was reached") from e
                logger.warning(f"[{task_id}] could not judge the comments, acting on them: {e}")
                return True
        if not wanted:
            logger.info(f"[{task_id}] no change asked for: {answer.get('reason')}")
        return wanted

    @staticmethod
    def _format(comments: list[dict]) -> str:
        parts = []
        for c in comments:
            where = f" on {c['path']}" + (f" line {c['line']}" if c.get("line") else "") \
                if c.get("path") else ""
            text = f"- {c['user']}{where}:"
            if c.get("hunk"):
                text += "\n  code:\n" + "\n".join(f"    {ln}" for ln in c["hunk"].splitlines()[-6:])
            if c.get("reply_to"):
                text += (f"\n  in reply to {c['reply_to']['user']}: "
                         f"{c['reply_to']['body'].strip()[:500]}")
            body = c["body"].strip()
            text += f"\n  {body[:_MAX_COMMENT]}" + (" [cut]" if len(body) > _MAX_COMMENT else "")
            parts.append(text)
        full = "\n".join(parts)
        return full if len(full) <= _MAX_REQUEST else full[:_MAX_REQUEST] + "\n[cut]"

    # ------------------------------------------------------------------ git
    @staticmethod
    def _fetch(path: str, refspecs: list[str]) -> subprocess.CompletedProcess:
        """Credentialed, but it only reads."""
        from agents.coding.git_manager import _git_env
        return subprocess.run(["git", "fetch", "--quiet", "--no-tags", "origin", *refspecs],
                              cwd=path, env=_git_env(), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=300)

    def _update_clone(self, clone: dict, number: int, base: str, conflict: bool
                      ) -> tuple[list[str], str, str]:
        """Bring the clone up to date with the PR and, on a conflict, with its base.

        Returns the files with conflicts, the commit the task's changes now count from
        ("" when that stays the same), and the resulting HEAD.
        """
        from agents.coding.git_manager import _run, merge_ref
        path = clone["path"]

        def git(*args) -> str:
            r = _run(["git", *args], cwd=path)
            if r.returncode != 0:
                raise FollowupError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-300:]}")
            return r.stdout.strip()
        if git("rev-parse", "--abbrev-ref", "HEAD") != clone["branch"]:
            raise FollowupError(f"the clone {path} is not on {clone['branch']}")
        if git("status", "--porcelain"):
            git("stash", "push", "--include-untracked", "-m", "before a pull request follow-up")
        r = self._fetch(path, [f"+refs/pull/{number}/head:{_PR_REF}", f"+refs/heads/{base}:{_BASE_REF}"])
        if r.returncode != 0:
            raise FollowupError(f"git fetch failed: {r.stderr.strip()[-300:]}")
        before = git("rev-parse", "HEAD")
        fork_point = git("merge-base", "HEAD", _BASE_REF)
        try:
            clashes = merge_ref(path, _PR_REF, "merge commits pushed to the pull request")
            if conflict:
                clashes += merge_ref(path, _BASE_REF, f"merge {base}")
        except RuntimeError:
            _run(["git", "merge", "--abort"], cwd=path)
            _run(["git", "reset", "--hard", before], cwd=path)
            raise
        now = git("merge-base", "HEAD", _BASE_REF)
        # Otherwise everything new on the base branch would count as the task's work.
        return sorted(set(clashes)), now if now != fork_point else "", git("rev-parse", "HEAD")
