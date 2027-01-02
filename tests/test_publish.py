"""Checking a session's work, and following its pull requests."""
import asyncio
import json
import subprocess

import pytest
from claude_agent_sdk import ResultMessage

from hub import checker, pulls, transcripts
from hub.manager import HubError, SessionManager
from hub.pulls import PullRequests, attention


# -- checks -------------------------------------------------------------------

class Reporter:
    """A session whose every turn ends with `report`."""
    report, made, during = "done", [], None

    def __init__(self, options):
        self.options, self.inbox = options, asyncio.Queue()
        Reporter.made.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_server_info(self):
        return None

    async def query(self, text):
        await self.inbox.put(text)
        self.asked = text

    async def receive_messages(self):
        while True:
            await self.inbox.get()
            if Reporter.during:
                Reporter.during()
            yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                                session_id="s", result=Reporter.report)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("1\n")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=ws, check=True)
    monkeypatch.setattr(transcripts, "conversation", lambda *a, **k: [
        {"role": "user", "text": "Add a limit"}, {"role": "assistant", "text": "Sure"},
        {"role": "user", "text": "[Hub check] old findings"}])
    Reporter.made, Reporter.during, Reporter.report = [], None, "done"
    return ws


def run(tmp_path, repo, scenario):
    async def main():
        async def elsewhere(_id):
            return False
        m = SessionManager(tmp_path / "s.json", lambda: None, elsewhere, client_factory=Reporter)
        work = await m.create(str(repo), "Add a limit")
        await until(lambda: work.status == "idle")
        try:
            await scenario(m, work)
        finally:
            await m.shutdown()
    asyncio.run(main())


async def until(check):
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("report, status", [
    ("All good.\nVERDICT: PASS", "pass"), ("It fails on 0.\n**VERDICT: PROBLEMS**", "problems"), ("Hmm.", "unclear")])
def test_check_result(tmp_path, repo, report, status):
    async def scenario(m, work):
        Reporter.report = report
        check = await m.start_check(work.id)
        await until(lambda: work.check["status"] != "running" and check.status == "stopped")
        assert work.check["status"] == status
        asked, options = Reporter.made[1].asked, Reporter.made[1].options
        assert "Add a limit" in asked and "old findings" not in asked and work.base in asked
        assert "Edit" in options.disallowed_tools and options.sandbox["enabled"]
        if status == "problems":
            await m.send_findings(work.id)
            assert "It fails on 0" in Reporter.made[0].asked and work.check["status"] == "sent"
        with pytest.raises(HubError):
            await m.send_findings(work.id)
        with pytest.raises(HubError):
            await m.start_check(check.id)
    run(tmp_path, repo, scenario)


def test_a_check_that_changed_the_project_does_not_count(tmp_path, repo):
    async def scenario(m, work):
        Reporter.report = "VERDICT: PASS"
        Reporter.during = lambda: (repo / "a.py").write_text("2\n")
        await m.start_check(work.id)
        await until(lambda: work.check["status"] == "void")
    run(tmp_path, repo, scenario)


def test_an_unfinished_check_is_not_left_running(tmp_path, repo):
    async def scenario(m, work):
        Reporter.during = None
        orig, Reporter.query = Reporter.query, lambda self, text: asyncio.sleep(0)
        try:
            check = await m.start_check(work.id)
        finally:
            Reporter.query = orig
        with pytest.raises(HubError, match="already running"):
            await m.start_check(work.id)
        await m.stop(check.id)
        assert work.check["status"] == "failed"
    run(tmp_path, repo, scenario)


def test_nothing_to_check_outside_a_repository(tmp_path, repo):
    async def scenario(m, _work):
        plain = tmp_path / "plain"
        plain.mkdir()
        other = await m.create(str(plain), "x")
        await until(lambda: other.status == "idle")
        with pytest.raises(HubError, match="git repository"):
            await m.start_check(other.id)
    run(tmp_path, repo, scenario)


def test_last_verdict_counts():
    assert checker.verdict("I may say VERDICT: PASS\nVERDICT: PASS\nNo:\nVERDICT: PROBLEMS") == "problems"


# -- pull requests ------------------------------------------------------------

def pr(**extra):
    return {"number": 1, "title": "T", "state": "OPEN", "isDraft": False, "author": {"login": "me"}, "mergeable": "MERGEABLE",
            "reviewDecision": "", "statusCheckRollup": [], "comments": [], "reviews": [],
            "commits": [{"committedDate": "2027-01-02T00:00:00Z"}], **extra}


def said(who, day):
    return {"author": {"login": who}, "createdAt": f"2027-01-0{day}T00:00:00Z"}


@pytest.mark.parametrize("data, notes", [
    (pr(), []),
    (pr(statusCheckRollup=[{"conclusion": "FAILURE"}, {"state": "ERROR"}, {"conclusion": "SUCCESS"}]), ["2 checks failing"]),
    (pr(mergeable="CONFLICTING"), ["merge conflict"]),
    (pr(comments=[said("ann", 1)]), []),                                       # before the last commit
    (pr(comments=[said("ann", 3)]), ["1 unanswered comment"]),
    (pr(comments=[said("ann", 3), said("me", 4)]), []),                        # answered
    (pr(comments=[said("codecov-commenter", 3), said("x[bot]", 3)]), []),
    (pr(reviewDecision="CHANGES_REQUESTED", reviews=[
        {"author": {"login": "ann"}, "submittedAt": "2027-01-03T00:00:00Z", "state": "CHANGES_REQUESTED"}]), ["changes requested"]),
])
def test_attention(data, notes):
    assert attention(data, "me") == notes


def test_pull_requests_of_a_session(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"

    def link(n, end="\n"):
        return json.dumps({"type": "pr-link", "prUrl": f"https://github.com/a/b/pull/{n}"}) + end
    path.write_text(link(1) + link(2) + link(3) + '{"type":"pr-link","prUrl":"--web"}\n' + link(4, end=""))
    monkeypatch.setattr(transcripts, "find", lambda _id: path)
    pulls._links.clear()
    asked = []

    async def gh(*args):
        if args[0] == "api":
            return "me\n"
        asked.append(args[2])
        n = int(args[2].rsplit("/", 1)[1])
        return json.dumps(pr(number=n, state="MERGED" if n == 1 else "OPEN", isDraft=n == 4,
                             author={"login": "ann" if n == 2 else "me"}))

    async def main():
        p = PullRequests(run=gh)
        await p.refresh(["s"])
        assert [(x["number"], x["state"]) for x in p.of("s")] == [(3, "OPEN")]
        with open(path, "a") as f:
            f.write("\n")                                                      # the last line is complete now
        asked.clear()
        assert await p.refresh(["s"], only_new=True) and [u[-2:] for u in asked] == ["/4"]
        assert not await p.refresh(["s"], only_new=True)
        p.recheck("s")
        assert await p.refresh(["s"], only_new=True)
        asked.clear()
        await p.refresh(["s"])
        assert [(x["number"], x["state"]) for x in p.of("s")] == [(3, "OPEN"), (4, "DRAFT")]
        assert not any(u.endswith("/1") for u in asked), "a merged one is not asked about again"
    asyncio.run(main())


def test_fixing_pull_requests_asks_the_session(tmp_path):
    from hub.server import Board
    sent = []
    board = Board(tmp_path / "s.json")

    async def send(session_id, text):
        sent.append((session_id, text))
    board.manager.send = send
    found = [{"url": "https://github.com/a/b/pull/1", "attention": []}]
    board.pulls.of = lambda _id: found
    with pytest.raises(HubError, match="Nothing"):
        asyncio.run(board.fix_pull_requests("s"))
    found[0]["attention"] = ["merge conflict"]
    asyncio.run(board.fix_pull_requests("s"))
    assert sent[0][0] == "s" and "pull/1: merge conflict" in sent[0][1]


def test_the_first_request_is_kept_in_a_long_session(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"

    def row(text):
        return json.dumps({"type": "user", "timestamp": "2027-01-02T00:00:00Z",
                           "message": {"role": "user", "content": text}}) + "\n"
    path.write_text(row("Build the thing") + row("x" * 5_000_000) + row("and test it"))
    monkeypatch.setattr(transcripts, "find", lambda _id: path)
    request = checker.request_of("s")
    assert request.startswith("Build the thing") and request.endswith("and test it")
    assert len(request) < checker.MAX_REQUEST_CHARS + 100
