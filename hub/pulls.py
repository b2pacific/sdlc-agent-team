"""Pull requests the sessions opened, and what on them needs attention."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil

from hub import transcripts

logger = logging.getLogger(__name__)
_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_FIELDS = ("number,title,url,state,isDraft,author,mergeable,reviewDecision,statusCheckRollup,"
           "comments,reviews,commits")
PER_SESSION = 10

_links: dict[str, tuple[int, list[str]]] = {}


def links(session_id: str) -> list[str]:
    """PRs linked in a transcript, newest last. Reads only what was added since last time."""
    path = transcripts.find(session_id)
    if not path:
        return []
    offset, urls = _links.get(session_id, (0, []))
    if path.stat().st_size < offset:
        offset, urls = 0, []
    with open(path, "rb") as f:
        f.seek(offset)
        for line in f:
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            if b'"pr-link"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            url = row.get("prUrl", "") if row.get("type") == "pr-link" else ""
            if _URL.fullmatch(url):
                urls = [u for u in urls if u != url] + [url]
    _links[session_id] = (offset, urls)
    return urls[-PER_SESSION:]


def _is_bot(login: str) -> bool:
    return bool(re.search(r"bot$|\[bot\]$|^app/|easycla|codecov|coderabbit|sonarcloud", login, re.I))


def attention(pr: dict, me: str) -> list[str]:
    """What the author should look at, in words. Empty when it is someone else's turn."""
    notes = []
    checks = pr.get("statusCheckRollup") or []
    failing = [c for c in checks if (c.get("conclusion") or c.get("state")) in ("FAILURE", "ERROR", "TIMED_OUT")]
    if failing:
        notes.append(f"{len(failing)} check{'s' if len(failing) > 1 else ''} failing")
    if pr.get("mergeable") == "CONFLICTING":
        notes.append("merge conflict")
    said = [(c["author"]["login"], c["createdAt"]) for c in pr.get("comments") or [] if c.get("author")]
    reviews = [r for r in pr.get("reviews") or [] if r.get("author") and r.get("submittedAt")]
    said += [(r["author"]["login"], r["submittedAt"]) for r in reviews if r.get("state") != "APPROVED"]
    mine = [at for who, at in said if who == me] + [c["committedDate"] for c in pr.get("commits") or []]
    waiting = [who for who, at in said if who != me and not _is_bot(who) and at > max(mine, default="")]
    if pr.get("reviewDecision") == "CHANGES_REQUESTED" and waiting:
        notes.append("changes requested")
    elif waiting:
        notes.append(f"{len(waiting)} unanswered comment{'s' if len(waiting) > 1 else ''}")
    return notes


class PullRequests:
    def __init__(self, run=None):
        self._run = run or self._gh
        self._me = ""
        self._known: dict[str, dict] = {}   # url -> what the board shows
        self._asked: set[str] = set()
        self._limit = asyncio.Semaphore(4)

    async def _gh(self, *args: str) -> str:
        exe = shutil.which("gh")
        if not exe:
            raise RuntimeError("the gh command was not found")
        proc = await asyncio.create_subprocess_exec(
            exe, *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 30)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("gh timed out") from None
        if proc.returncode:
            raise RuntimeError(err.decode(errors="replace").strip()[-300:])
        return out.decode(errors="replace")

    async def _update(self, url: str) -> None:
        async with self._limit:
            try:
                pr = json.loads(await self._run("pr", "view", url, "--json", _FIELDS))
            except (RuntimeError, ValueError) as e:
                logger.info("Could not read %s: %s", url, e)
                return
        mine = (pr.get("author") or {}).get("login") == self._me
        self._known[url] = {
            "url": url, "number": pr["number"], "title": pr["title"], "mine": mine,
            "state": "DRAFT" if pr["state"] == "OPEN" and pr.get("isDraft") else pr["state"],
            "attention": attention(pr, self._me) if mine and pr["state"] == "OPEN" else [],
        }

    async def refresh(self, session_ids: list[str], only_new: bool = False) -> bool:
        """Ask GitHub about the sessions' PRs. Returns whether there was anything to ask."""
        urls = {u for ids in await asyncio.to_thread(lambda: [links(i) for i in session_ids]) for u in ids}
        todo = [u for u in urls if self._known.get(u, {}).get("state") not in ("MERGED", "CLOSED")
                and not (only_new and u in self._asked)]
        self._asked.update(todo)
        if todo and not self._me:
            try:
                self._me = (await self._run("api", "user", "--jq", ".login")).strip()
            except RuntimeError as e:
                logger.warning("Pull requests are not shown: %s", e)
                return False
        await asyncio.gather(*(self._update(u) for u in todo))
        return bool(todo)

    def recheck(self, session_id: str) -> None:
        """Ask about a session's PRs again at the next refresh: it may just have changed them."""
        self._asked.difference_update(_links.get(session_id, (0, []))[1])

    def of(self, session_id: str) -> list[dict]:
        """The user's own open PRs from one session."""
        known = [self._known[u] for u in _links.get(session_id, (0, []))[1][-PER_SESSION:] if u in self._known]
        return [p for p in known if p["mine"] and p["state"] in ("OPEN", "DRAFT")]
