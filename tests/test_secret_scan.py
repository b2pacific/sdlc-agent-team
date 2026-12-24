"""Nothing that looks like a password or key is pushed (utils/secret_scan.py). Real git.

The fake secrets are put together at run time, so this file doesn't contain any."""
from __future__ import annotations

import subprocess

import pytest

import config
from tests.test_delivery import FakeGH, _agent, _git, repo  # noqa: F401
from utils import notify, secret_scan
from utils.secret_scan import redact, scan_unpublished

GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2
KEY = "-----BEGIN RSA PRIVATE " + "KEY-----\nMIIEowIBAAKCAQEA7bq9Zx81kd03jf\nabc\n"
RANDOM = "q8Zr2" + "Lx7Vn4Tb9Wk3Ys6"


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(config, "SECRET_SCAN_ALLOW", "")
    monkeypatch.setattr(config, "DELIVERY_NO_CI_GRACE_SEC", 0)
    told = []
    monkeypatch.setattr(notify, "human_needed", lambda *a, **k: told.append(a))
    return told


def commit(ws, name, text, message="more"):
    path = ws / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    _git(ws, "add", "-A", "-f")
    _git(ws, "commit", "-qm", message)


def deliver(repo, gh=None):  # noqa: F811
    return _agent(gh or FakeGH()).run(repo["task"], {"overall_status": "passed", "summary": "ok"})


def test_a_secret_stops_the_push_and_a_human_is_told(repo, quiet):  # noqa: F811
    commit(repo["ws"], "app.py", f"v2\n\nTOKEN = '{GITHUB}'\n")
    r = deliver(repo)
    assert r.status == "error" and repo["pushes"] == [] and len(quiet) == 1
    assert "GitHub token in app.py:3" in r.error and GITHUB not in r.error


def test_a_secret_removed_in_a_later_commit_still_counts(repo):  # noqa: F811
    commit(repo["ws"], "app.py", f"k = '{GITHUB}'\n")
    commit(repo["ws"], "app.py", "k = None\n")
    assert deliver(repo).status == "error" and repo["pushes"] == []


def test_leftover_files_are_checked_too(repo):  # noqa: F811
    (repo["ws"] / "debug.log").write_text(f"Authorization: {GITHUB}\n")
    assert "debug.log:1" in deliver(repo).error and repo["pushes"] == []


def test_a_checked_finding_can_be_let_through(repo, monkeypatch):  # noqa: F811
    commit(repo["ws"], "app.py", f"k = '{GITHUB}'\n")
    monkeypatch.setattr(config, "SECRET_SCAN_ALLOW", f"0123, {scan_unpublished(str(repo['ws']))[0].id}")
    assert deliver(repo).status == "delivered"


def test_what_github_already_has_is_not_checked_again(repo):  # noqa: F811
    commit(repo["ws"], "old.py", f"k = '{GITHUB}'\n")
    _git(repo["ws"], "update-ref", "refs/remotes/origin/main", "HEAD")
    commit(repo["ws"], "new.py", "k = 1\n")
    assert scan_unpublished(str(repo["ws"])) == []
    assert deliver(repo).status == "delivered"


def test_merging_the_base_does_not_check_its_code_but_a_merge_edit_counts(repo):  # noqa: F811
    ws = repo["ws"]
    _git(ws, "checkout", "-q", "main")
    commit(ws, "app.py", f"k = '{GITHUB}'\n")
    _git(ws, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(ws, "checkout", "-q", "feat/lru")
    subprocess.run(["git", "merge", "-q", "main"], cwd=ws, capture_output=True)
    (ws / "app.py").write_text("v2\n")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-qm", "merge main")
    assert scan_unpublished(str(ws)) == []
    commit(ws, "b.py", "1\n")
    _git(ws, "checkout", "-q", "-b", "side", "HEAD~1")
    commit(ws, "b.py", "2\n")
    subprocess.run(["git", "merge", "-q", "feat/lru"], cwd=ws, capture_output=True)
    (ws / "b.py").write_text(f"3\n{GITHUB}\n")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-qm", "merge")
    assert [(f.path, f.line) for f in scan_unpublished(str(ws))] == [("b.py", 2)]


def test_no_push_when_the_check_fails(repo, monkeypatch):  # noqa: F811
    import agents.coding.git_manager as gm
    real = gm._run
    monkeypatch.setattr(gm, "_run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 124, "", "timed out")
                        if "log" in cmd and "-p" in cmd else real(cmd, **k))
    r = deliver(repo)
    assert "could not check" in r.error and repo["pushes"] == []


def test_the_pr_text_is_cleaned(repo):  # noqa: F811
    repo["task"]["description"] = f"Use {GITHUB} to log in\nDeliver: pr"
    bodies = []

    class GH(FakeGH):
        def __call__(self, args):
            if args[:2] == ["pr", "create"]:
                bodies.append(open(args[args.index("--body-file") + 1]).read()
                              + args[args.index("--title") + 1])
            return super().__call__(args)
    assert deliver(repo, GH()).status == "delivered"
    assert GITHUB not in bodies[0] and "[removed: GitHub token]" in bodies[0]


@pytest.mark.parametrize("name,text", [
    ("key.txt", KEY), ("a.py", "K = '" + KEY.replace("\n", "\\n") + "'"),
    ("a.py", "aws = 'AKIA" + "Q7RT2LMN8PZX4KWV'"), ("a.py", "sk-ant-" + RANDOM * 2),
    ("a.py", "postgres://app:" + RANDOM + "@db.internal/x"),
    ("settings.py", f'DB_PASSWORD = "{RANDOM}"'), ("c.yml", f'api_key: "{RANDOM}"'),
    ("mac.txt", f"one\r{GITHUB}\rthree"), ("bin.dat", f"\0\1\2{GITHUB}\0"),
    (".env", "DEBUG=1"), ("conf/.env.local", "A=1"), ("id_ed25519", "x"), ("with space.p12", "x"),
])
def test_found(repo, name, text):  # noqa: F811
    commit(repo["ws"], name, text)
    assert len(scan_unpublished(str(repo["ws"]))) == 1


@pytest.mark.parametrize("name,text", [
    ("a.py", 'password = os.environ["DB_PASSWORD_PRODUCTION_1"]'), ("a.py", "token = get_token(user_id)"),
    (".env.example", "API_KEY=your-key-here"), ("a.py", 'API_KEY = "your-api-key-goes-here-123"'),
    ("a.py", "AWS = 'AKIA" + "IOSFODNN7EXAMPLE'"), ("a.py", "'ghp_" + "x" * 40 + "'"),
    ("a.py", 'HEADER = "-----BEGIN PRIVATE ' + 'KEY-----"\nif HEADER in text:\n    pass'),
    ("tests/test_a.py", f'password = "{RANDOM}"'), ("a.py", 'secret_name = "projects/my/secrets/db"'),
    ("a.md", "postgres://user:password@localhost/db"), ("package-lock.json", '"integrity": "sha512-' + RANDOM * 4 + '"'),
    ("a.py", "url = 'https://${USER}:${PASSWORD}@host/'"),
])
def test_not_found(repo, name, text):  # noqa: F811
    commit(repo["ws"], name, text)
    assert scan_unpublished(str(repo["ws"])) == []


def test_this_machines_own_secrets_are_recognised(repo, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SOME_API_KEY", "plain-words-only-key")
    monkeypatch.setenv("MAX_TOKENS", "200000000000000")
    monkeypatch.setenv("KEY_FILE", "/home/me/some/key.json")
    commit(repo["ws"], "tests/test_x.py", "a = 'plain-words-only-key'\nb = 200000000000000\nc='/home/me/some/key.json'")
    commit(repo["ws"], "x.py", "1", message="use plain-words-only-key")
    found = scan_unpublished(str(repo["ws"]))
    assert sorted(f.path for f in found) == ["tests/test_x.py", "the commit message"]
    assert "plain-words" not in str(found[0]) and "SOME_API_KEY" in str(found[0])
    assert redact("a plain-words-only-key b") == "a [removed: the value of SOME_API_KEY] b"
