"""What a session may publish (hub/guard.py, hub/secret_scan.py). Real git.

The fake secrets are put together at run time, so this file doesn't contain any."""
import asyncio
import subprocess

import pytest

from hub.guard import Blocked, before_bash, review
from hub.secret_scan import scan_unpublished

GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2
KEY = "-----BEGIN RSA PRIVATE " + "KEY-----\nMIIEowIBAAKCAQEA7bq9Zx81kd03jf\nabc\n"
RANDOM = "q8Zr2" + "Lx7Vn4Tb9Wk3Ys6"


def git(ws, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=ws, check=True,
                          capture_output=True, text=True).stdout


def commit(ws, name, text, message="more"):
    path = ws / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    git(ws, "add", "-A", "-f")
    git(ws, "commit", "-qm", message)


@pytest.fixture(autouse=True)
def no_allowance(monkeypatch):
    monkeypatch.delenv("SECRET_SCAN_ALLOW", raising=False)


@pytest.fixture
def ws(tmp_path):
    """A clone on a feature branch, whose main is already published."""
    ws = tmp_path / "work tree"
    ws.mkdir()
    git(ws, "init", "-q", "-b", "main")
    commit(ws, "app.py", "v1\n")
    git(ws, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(ws, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(ws, "checkout", "-q", "-b", "feat/x")
    commit(ws, "app.py", "v2\n")
    return ws


PUSHES = ["git push", "git push -u origin feat/x", "cd . && git push origin HEAD 2>&1 | tail -3",
          "GIT_TRACE=0 git -c a.b=c push origin feat/x:feat/y", "git status; git push"]


@pytest.mark.parametrize("command", PUSHES)
def test_a_secret_stops_every_kind_of_push(ws, command):
    assert review(command, str(ws)) == ""
    commit(ws, "app.py", f"v3\n\nTOKEN = '{GITHUB}'\n")
    commit(ws, "app.py", "removed again\n")
    with pytest.raises(Blocked, match="GitHub token in app.py:3") as e:
        review(command, str(ws))
    assert GITHUB not in str(e.value)


def test_the_folder_and_branch_being_pushed_are_checked(ws, tmp_path):
    commit(ws, "a.py", f"k = '{GITHUB}'\n")
    git(ws, "checkout", "-q", "main")
    assert review("git push origin feat/clean || true".replace("feat/clean", "HEAD:feat/clean"), str(ws)) == ""
    for command in ("git push origin feat/x", f"git -C '{ws}' push origin feat/x", f"cd '{ws}' && git push origin feat/x",
                    "git push origin --all"):
        with pytest.raises(Blocked, match="secrets"):
            review(command, str(ws if command.endswith(("n feat/x", "--all")) and "'" not in command else tmp_path))


@pytest.mark.parametrize("command", [
    "git push origin $(git branch --show-current)", "git commit -qm x && git push", "bash -c 'git push'",
    "git push origin no-such-branch", "git push origin 'unclosed"])
def test_a_push_that_cannot_be_checked_is_refused(ws, command):
    with pytest.raises(Blocked):
        review(command, str(ws))


@pytest.mark.parametrize("command", [
    "git push -f", "git push --force-with-lease origin feat/x", "git push origin +feat/x", "git push origin feat/x:main",
    "git push origin --delete feat/old", "git push origin :feat/old", "gh pr merge 3 --squash"])
def test_risky_ones_always_ask(ws, command):
    assert review(command, str(ws))


def test_a_plain_push_on_main_asks(ws):
    git(ws, "checkout", "-q", "main")
    assert "main branch" in review("git push", str(ws))


@pytest.mark.parametrize("command", [
    "git stash push -m x", 'git commit -m "explain git push"', "ls", "gh pr view 3", "git log --grep push",
    "git commit -F - <<'X'\nit's about git push\nX"])
def test_other_commands_are_left_alone(tmp_path, command):
    try:
        assert review(command, str(tmp_path)) == ""
    except Blocked:
        assert "<<" in command      # an unreadable line that mentions a push is refused, which is safe


def test_secrets_in_pull_request_text(ws):
    with pytest.raises(Blocked, match="GitHub token"):
        review(f"gh pr create --title x --body 'use {GITHUB}'", str(ws))


def test_hook_answers(ws):
    def hook(command):
        out = asyncio.run(before_bash({"tool_input": {"command": command}, "cwd": str(ws)}, None, None))
        return out.get("hookSpecificOutput", {}).get("permissionDecision")
    assert hook("git push") is None and hook("git push -f") == "ask"
    commit(ws, "k.py", f"k = '{GITHUB}'\n")
    assert hook("git push -f") == "deny"


def test_a_checked_finding_can_be_let_through(ws, monkeypatch):
    commit(ws, "app.py", f"k = '{GITHUB}'\n")
    monkeypatch.setenv("SECRET_SCAN_ALLOW", f"0123, {scan_unpublished(str(ws))[0].id}")
    assert review("git push", str(ws)) == ""


def test_published_and_merged_code_is_not_checked_again(ws):
    git(ws, "checkout", "-q", "main")
    commit(ws, "base.py", f"k = '{GITHUB}'\n")
    git(ws, "update-ref", "refs/remotes/upstream/main", "HEAD")
    git(ws, "checkout", "-q", "feat/x")
    git(ws, "merge", "-q", "--no-edit", "main")
    assert scan_unpublished(str(ws)) == []


@pytest.mark.parametrize("name,text", [
    ("key.txt", KEY), ("a.py", "K = '" + KEY.replace("\n", "\\n") + "'"),
    ("a.py", "aws = 'AKIA" + "Q7RT2LMN8PZX4KWV'"), ("a.py", "sk-ant-" + RANDOM * 2),
    ("a.py", "postgres://app:" + RANDOM + "@db.internal/x"),
    ("settings.py", f'DB_PASSWORD = "{RANDOM}"'), ("c.yml", f'api_key: "{RANDOM}"'),
    ("mac.txt", f"one\r{GITHUB}\rthree"), ("bin.dat", f"\0\1\2{GITHUB}\0"),
    (".env", "DEBUG=1"), ("conf/.env.local", "A=1"), ("id_ed25519", "x"), ("with space.p12", "x"),
])
def test_found(ws, name, text):
    commit(ws, name, text)
    assert len(scan_unpublished(str(ws))) == 1


@pytest.mark.parametrize("name,text", [
    (".env.example", "KEY=your_key_here"), ("a.py", "token = os.environ['GITHUB_TOKEN']"),
    ("a.py", 'password = "changeme-please-123"'), ("a.py", 'URL = "postgres://user:password@localhost/db"'),
    ("tests/test_a.py", f'token = "{RANDOM}"'), ("a.py", 'secret_name = "my-application-secret"'),
])
def test_not_found(ws, name, text):
    commit(ws, name, text)
    assert scan_unpublished(str(ws)) == []


@pytest.mark.parametrize("command", [
    "if true; then git push origin main; fi", "for i in 1; do git push origin main; done", "{ git push origin main; }",
    "! git push origin main", "time git push origin main", "env A=b git push origin main", "command git push origin main",
    "sudo -u me /usr/bin/git push origin main", "timeout 30 git push origin main", "nohup git push origin main &"])
def test_a_push_is_seen_behind_keywords_and_wrappers(ws, command):
    assert "main branch" in review(command, str(ws))


@pytest.mark.parametrize("command", [
    "gh pr merge 1", "gh -R o/r pr merge 1", "gh pr -R o/r merge 1 --squash", "env gh pr merge 1", "bash -c 'gh pr merge 1'",
    "gh api -X PUT repos/o/r/pulls/1/merge", "gh api graphql -f query='mutation{mergePullRequest(input:{})}'"])
def test_every_way_to_merge_asks(ws, command):
    assert "merges" in review(command, str(ws))


@pytest.mark.parametrize("command", ["gh pr view 1", "gh -R o/r pr list", "gh api repos/o/r/pulls/1", "env | grep git",
                                     "git commit -m 'push it'", "git stash push", "time ls"])
def test_ordinary_commands_are_left_alone(ws, command):
    assert review(command, str(ws)) == ""


def test_xargs_cannot_hide_a_push(ws):
    with pytest.raises(Blocked):
        review("echo main | xargs git push origin", str(ws))
