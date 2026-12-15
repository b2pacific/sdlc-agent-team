"""Phase 1 — OS-level command sandbox (utils/sandbox.py), egress proxy
(utils/egress_proxy.py) and the hardened trusted-git path.

Seatbelt integration tests run only where sandbox-exec works (macOS); the rest
are platform-independent.
"""
from __future__ import annotations

import http.server
import os
import socket
import subprocess
import sys
import threading
import time
import uuid

import pytest

from utils import sandbox


@pytest.fixture
def ws_root(tmp_path, monkeypatch):
    """Isolated WORKSPACE_DIR with two task workspaces."""
    import config
    root = tmp_path / "workspace"
    (root / "task_a").mkdir(parents=True)
    (root / "task_b").mkdir()
    (root / "task_b" / "secret.txt").write_text("B-secret")
    monkeypatch.setattr(config, "WORKSPACE_DIR", str(root))
    monkeypatch.setattr(config, "REPO_CACHE_DIR", str(root / "_repo_cache"))
    return root


@pytest.fixture
def fresh_status(monkeypatch):
    monkeypatch.setattr(sandbox, "_status", None)
    yield
    sandbox._status = None


seatbelt = pytest.mark.skipif(
    not sandbox._probe_seatbelt()[0], reason="Seatbelt (sandbox-exec) unavailable",
)


# --------------------------------------------------------------------------- status
class TestStatus:
    def test_off(self, monkeypatch, fresh_status):
        import config
        monkeypatch.setattr(config, "COMMAND_SANDBOX", "off")
        st = sandbox.status()
        assert (st.backend, st.active, st.refuse) == ("none", False, False)

    def test_required_but_unavailable_refuses(self, monkeypatch, fresh_status, tmp_path):
        import config
        monkeypatch.setattr(config, "COMMAND_SANDBOX", "auto")
        monkeypatch.setattr(config, "SANDBOX_REQUIRED", True)
        monkeypatch.setattr(sandbox, "_probe_seatbelt", lambda: (False, "nope"))
        monkeypatch.setattr(sandbox, "_probe_appcontainer", lambda: (False, "nope"))
        st = sandbox.status()
        assert st.refuse and not st.active
        r = sandbox.run("echo ran > marker", cwd=str(tmp_path))
        assert r.returncode == 126 and "Refused" in r.stderr
        assert not (tmp_path / "marker").exists()

    def test_trusted_commands_still_run_when_refusing(self, monkeypatch, fresh_status, tmp_path):
        import config
        monkeypatch.setattr(config, "COMMAND_SANDBOX", "auto")
        monkeypatch.setattr(config, "SANDBOX_REQUIRED", True)
        monkeypatch.setattr(sandbox, "_probe_seatbelt", lambda: (False, "nope"))
        monkeypatch.setattr(sandbox, "_probe_appcontainer", lambda: (False, "nope"))
        r = sandbox.run("echo ok", cwd=str(tmp_path), trusted=True)
        assert r.returncode == 0 and r.stdout.strip() == "ok"

    def test_not_required_runs_unconfined(self, monkeypatch, fresh_status, tmp_path):
        import config
        monkeypatch.setattr(config, "COMMAND_SANDBOX", "auto")
        monkeypatch.setattr(config, "SANDBOX_REQUIRED", False)
        monkeypatch.setattr(sandbox, "_probe_seatbelt", lambda: (False, "nope"))
        monkeypatch.setattr(sandbox, "_probe_appcontainer", lambda: (False, "nope"))
        assert sandbox.run("echo ok", cwd=str(tmp_path)).stdout.strip() == "ok"

    def test_unknown_backend_fails_closed(self, monkeypatch, fresh_status):
        import config
        monkeypatch.setattr(config, "COMMAND_SANDBOX", "docker-ish")
        assert sandbox.status().refuse


# --------------------------------------------------------------------------- profile
class TestProfile:
    def test_denies_secrets_and_project_files(self, ws_root):
        import config
        prof = sandbox.build_profile(str(ws_root / "task_a"))
        home = os.path.realpath(os.path.expanduser("~"))
        for p in (".ssh", ".aws", ".config/gh", ".netrc", "Library/Keychains", ".claude"):
            assert f'(deny file-read* (subpath {sandbox._q(os.path.join(home, p))}))' in prof
        assert sandbox._q(os.path.join(os.path.realpath(config.BASE_DIR), ".env")) in prof
        assert sandbox._q(os.path.join(os.path.realpath(config.BASE_DIR), ".chat_secret")) in prof
        assert f'localhost:{config.CHAT_PORT}' in prof
        assert "docker\\.sock$" in prof
        assert '(deny mach-lookup (global-name "com.apple.SecurityServer"))' in prof

    def test_protects_existing_git_config_and_hooks(self, ws_root):
        ws = ws_root / "task_a"
        (ws / ".git" / "hooks").mkdir(parents=True)
        prof = sandbox.build_profile(str(ws))
        gd = os.path.realpath(ws / ".git")
        assert f'(deny file-write* (literal {sandbox._q(os.path.join(gd, "config"))}))' in prof
        assert f'(deny file-write* (subpath {sandbox._q(os.path.join(gd, "hooks"))}))' in prof

    @pytest.mark.parametrize("mode,denies_net", [("allowlist", True), ("none", True), ("open", False)])
    def test_network_modes(self, ws_root, monkeypatch, mode, denies_net):
        import config
        monkeypatch.setattr(config, "SANDBOX_NETWORK", mode)
        prof = sandbox.build_profile(str(ws_root / "task_a"))
        assert ("(deny network-outbound)\n" in prof) is denies_net

    @pytest.mark.skipif(os.name == "nt", reason="Windows forbids quotes in file names")
    def test_quotes_are_escaped(self, tmp_path, monkeypatch):
        import config
        weird = tmp_path / 'we"ird\\ws'
        weird.mkdir()
        monkeypatch.setattr(config, "WORKSPACE_DIR", str(tmp_path / "root"))
        prof = sandbox.build_profile(str(weird))
        assert 'we\\"ird\\\\ws' in prof

    def test_env_redirects_installs_and_sets_proxy(self, ws_root):
        env = sandbox.sandbox_env({"PATH": "/usr/bin"}, str(ws_root / "task_a"), 4567)
        state = sandbox.state_dir(str(ws_root / "task_a"))
        assert env["PYTHONUSERBASE"].startswith(state)
        assert env["GOBIN"].startswith(state)
        assert env["HTTPS_PROXY"] == "http://127.0.0.1:4567"
        assert "localhost" in env["NO_PROXY"]
        assert "-Dhttps.proxyPort=4567" in env["MAVEN_OPTS"]
        path = env["PATH"].split(os.pathsep)
        assert path[0] == os.path.join(state, "pyuser/bin")
        assert os.path.join(state, "gobin") in path and path[-1] == "/usr/bin"
        assert not state.startswith(os.path.realpath(ws_root / "task_a"))

    def test_remove_state(self, ws_root):
        ws = str(ws_root / "task_a")
        state = sandbox.state_dir(ws)
        assert os.path.isdir(state)
        sandbox.remove_state(ws)
        assert not os.path.exists(state)


# --------------------------------------------------------------------------- proxy
class TestEgressProxy:
    @pytest.mark.parametrize("host,ok", [
        ("pypi.org", True), ("files.pythonhosted.org", True),
        ("sub.github.com", True), ("PyPI.org.", True),
        ("evilpypi.org", False), ("pypi.org.evil.com", False), ("", False),
    ])
    def test_host_matching(self, host, ok):
        from utils.egress_proxy import host_allowed
        assert host_allowed(host, ["pypi.org", "files.pythonhosted.org", "github.com"]) is ok

    @pytest.fixture
    def proxy(self, monkeypatch):
        from utils import egress_proxy
        egress_proxy.stop()
        monkeypatch.setattr(egress_proxy, "_ALLOWED_PORTS", frozenset({80, 443}))
        yield egress_proxy
        egress_proxy.stop()

    def _raw(self, port, payload: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(payload)
            chunks = []
            s.settimeout(5)
            try:
                while True:
                    data = s.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
            except socket.timeout:
                pass
            return b"".join(chunks)

    def test_blocks_unlisted_connect(self, proxy):
        port = proxy.start(["pypi.org"])
        resp = self._raw(port, b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example\r\n\r\n")
        assert resp.startswith(b"HTTP/1.1 403")
        assert b"evil.example" in resp

    def test_blocks_disallowed_port(self, proxy):
        port = proxy.start(["pypi.org"])
        resp = self._raw(port, b"CONNECT pypi.org:22 HTTP/1.1\r\n\r\n")
        assert resp.startswith(b"HTTP/1.1 403")

    def test_tunnels_allowed_connect_and_forwards_http(self, proxy, monkeypatch):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = f"hello {self.path}".encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        up_port = upstream.server_address[1]
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        try:
            monkeypatch.setattr(proxy, "_ALLOWED_PORTS", frozenset({up_port}))
            port = proxy.start(["127.0.0.1"])
            # Plain HTTP forward.
            resp = self._raw(port, (
                f"GET http://127.0.0.1:{up_port}/x?y=1 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{up_port}\r\nProxy-Authorization: nope\r\n\r\n"
            ).encode())
            assert b"200" in resp.split(b"\r\n", 1)[0]
            assert resp.endswith(b"hello /x?y=1")
            # CONNECT tunnel, then speak HTTP through it.
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                s.sendall(f"CONNECT 127.0.0.1:{up_port} HTTP/1.1\r\n\r\n".encode())
                assert s.recv(1024).startswith(b"HTTP/1.1 200")
                s.sendall(b"GET /tunnel HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                data = b""
                while not data.endswith(b"hello /tunnel"):
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                assert data.endswith(b"hello /tunnel")
        finally:
            upstream.shutdown()


# --------------------------------------------------------------------------- seatbelt
@seatbelt
class TestSeatbeltEnforcement:
    @pytest.fixture(autouse=True)
    def _active(self, monkeypatch, fresh_status):
        import config
        monkeypatch.setattr(config, "COMMAND_SANDBOX", "auto")
        monkeypatch.setattr(config, "SANDBOX_NETWORK", "none")
        assert sandbox.status().active

    def _run(self, ws, cmd, **kw):
        return sandbox.run(cmd, cwd=str(ws), timeout=30, **kw)

    def test_workspace_writable(self, ws_root):
        r = self._run(ws_root / "task_a", "echo hi > f.txt && cat f.txt")
        assert r.returncode == 0 and r.stdout.strip() == "hi"

    def test_home_not_writable(self, ws_root):
        target = os.path.expanduser(f"~/.sbx-test-{uuid.uuid4().hex}")
        r = self._run(ws_root / "task_a", f"echo x > {target}")
        assert r.returncode != 0
        assert not os.path.exists(target)

    def test_other_task_workspace_not_readable(self, ws_root):
        r = self._run(ws_root / "task_a", "cat ../task_b/secret.txt")
        assert r.returncode != 0 and "B-secret" not in r.stdout

    def test_extra_deny_read(self, ws_root, tmp_path, monkeypatch):
        import config
        secret_dir = tmp_path / "vault"
        secret_dir.mkdir()
        (secret_dir / "k").write_text("TOPSECRET")
        monkeypatch.setattr(config, "SANDBOX_DENY_READ_EXTRA", [str(secret_dir)])
        r = self._run(ws_root / "task_a", f"cat {secret_dir}/k")
        assert "TOPSECRET" not in r.stdout

    def test_git_hooks_and_config_protected(self, ws_root):
        ws = ws_root / "task_a"
        subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
        r = self._run(ws, "echo '#!/bin/sh' > .git/hooks/pre-commit")
        assert r.returncode != 0
        r = self._run(ws, "git config core.fsmonitor 'touch /tmp/pwned'")
        assert r.returncode != 0
        assert "fsmonitor" not in (ws / ".git" / "config").read_text()

    def test_direct_network_blocked_but_localhost_ok(self, ws_root):
        import config
        script = (
            "import socket\n"
            "def t(h,p):\n"
            "  s=socket.socket(); s.settimeout(3)\n"
            "  try: s.connect((h,p)); return 'open'\n"
            "  except PermissionError: return 'denied'\n"
            "  except OSError: return 'refused'\n"
            f"print(t('1.1.1.1',443), t('127.0.0.1',9), t('127.0.0.1',{config.CHAT_PORT}))\n"
        )
        (ws_root / "task_a" / "net.py").write_text(script)
        r = self._run(ws_root / "task_a", "/usr/bin/python3 net.py")
        assert r.stdout.split() == ["denied", "refused", "denied"], r.stderr

    def test_timeout_kills_process_group(self, ws_root):
        ws = ws_root / "task_a"
        with pytest.raises(subprocess.TimeoutExpired):
            sandbox.run("sleep 30 & echo $! > child.pid; wait", cwd=str(ws), timeout=1)
        pid = int((ws / "child.pid").read_text())
        time.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    def test_workspace_tool_runner_is_sandboxed(self, ws_root):
        from utils.workspace_tools import WorkspaceToolRunner
        r = WorkspaceToolRunner(str(ws_root / "task_a"))
        res = r.execute("run_command", {"command": "cat ../task_b/secret.txt"})
        assert "B-secret" not in res.get("stdout", "")


# --------------------------------------------------------------------------- trusted git
class TestTrustedGit:
    def _repo(self, path):
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "base"], cwd=path, check=True)
        return path

    def test_commit_message_is_not_shell_interpreted(self, ws_root, monkeypatch, tmp_path):
        from agents.coding import git_manager
        repo = self._repo(ws_root / "task_a")
        marker = tmp_path / "PWNED"
        msg = f'fix $(touch {marker}) `touch {marker}` "q"'
        monkeypatch.setattr(git_manager, "_generate_commit_message", lambda *a: msg)
        (repo / "x.txt").write_text("x")
        git_manager.commit_changes("t1", str(repo))
        assert not marker.exists()
        log = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=repo,
                             capture_output=True, text=True).stdout.strip()
        assert log == msg

    def test_planted_fsmonitor_does_not_run(self, ws_root, tmp_path):
        from agents.coding import git_manager
        repo = self._repo(ws_root / "task_a")
        marker = tmp_path / "fsmon_ran"
        subprocess.run(["git", "config", "core.fsmonitor", f"touch {marker}; false"],
                       cwd=repo, check=True)
        (repo / "dirty.txt").write_text("d")
        git_manager.capture_repo_state(str(repo))
        from utils.workspace_state import inspect_workspace_state
        inspect_workspace_state(str(repo), original_commit="HEAD")
        assert not marker.exists()

    def test_trusted_git_env_has_no_credentials(self, monkeypatch):
        from utils.safe_env import trusted_git_env
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
        env = trusted_git_env()
        assert "GITHUB_TOKEN" not in env
        keys = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                for i in range(int(env["GIT_CONFIG_COUNT"]))}
        assert keys["core.fsmonitor"] == "false"
        assert keys["core.hooksPath"] == "/dev/null"
        assert keys["commit.gpgSign"] == "false"


# --------------------------------------------------------------------------- eval findings
class TestWorkspacePathNormalization:
    """Eval run: QA wrote workspace/<task>/test_x.py into a nested copy."""

    def _runner(self, root, name="task_x"):
        from utils.workspace_tools import WorkspaceToolRunner
        ws = root / "workspace" / name
        ws.mkdir(parents=True)
        return ws, WorkspaceToolRunner(str(ws))

    @pytest.mark.parametrize("given", [
        "workspace/task_x/test_a.py", "task_x/test_a.py", "./workspace/task_x/test_a.py",
    ])
    def test_restated_workspace_prefix_is_stripped(self, tmp_path, given):
        ws, r = self._runner(tmp_path)
        assert "error" not in r.execute("write_workspace_file", {"path": given, "content": "x"})
        assert (ws / "test_a.py").read_text() == "x"
        assert not (ws / "workspace").exists() and not (ws / "task_x").exists()
        assert r.execute("read_workspace_file", {"path": given})["content"] == "x"

    def test_real_subdirectory_is_respected(self, tmp_path):
        ws, r = self._runner(tmp_path)
        (ws / "workspace").mkdir()
        r.execute("write_workspace_file", {"path": "workspace/task_x/a.py", "content": "y"})
        assert (ws / "workspace" / "task_x" / "a.py").exists()

    def test_unrelated_relative_path_untouched(self, tmp_path):
        ws, r = self._runner(tmp_path)
        r.execute("write_workspace_file", {"path": "src/mod.py", "content": "z"})
        assert (ws / "src" / "mod.py").exists()


class TestTaskWorkspaceRepo:
    """Eval run: internal workspaces resolved to the orchestrator's own repo."""

    @pytest.fixture
    def nested(self, tmp_path, monkeypatch):
        import config
        proj = tmp_path / "proj"
        proj.mkdir()
        g = ["git", "-c", "user.name=u", "-c", "user.email=u@u"]
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        (proj / ".gitignore").write_text("workspace/\n")
        (proj / "app.py").write_text("v1\n")
        subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
        subprocess.run(g + ["commit", "-qm", "base"], cwd=proj, check=True)
        (proj / "app.py").write_text("USER'S UNCOMMITTED WORK\n")  # dirty tracked file
        ws_root = proj / "workspace"
        ws = ws_root / "t1"
        ws.mkdir(parents=True)
        monkeypatch.setattr(config, "WORKSPACE_DIR", str(ws_root))
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=proj,
                              capture_output=True, text=True).stdout.strip()
        return proj, ws, head

    def _parent_untouched(self, proj, head):
        now = subprocess.run(["git", "rev-parse", "HEAD"], cwd=proj,
                             capture_output=True, text=True).stdout.strip()
        staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=proj,
                                capture_output=True, text=True).stdout.strip()
        assert now == head and staged == ""
        assert (proj / "app.py").read_text() == "USER'S UNCOMMITTED WORK\n"

    def test_ensure_repo_isolates_commits(self, nested, monkeypatch):
        from agents.coding import git_manager
        proj, ws, head = nested
        baseline = git_manager.ensure_workspace_repo(str(ws))
        assert baseline and (ws / ".git").is_dir()
        assert "node_modules/" in (ws / ".gitignore").read_text()
        monkeypatch.setattr(git_manager, "_generate_commit_message", lambda *a: "feat: x")
        (ws / "lru.py").write_text("code\n")
        git_manager.commit_changes("t1", str(ws))
        log = subprocess.run(["git", "log", "--format=%s"], cwd=ws,
                             capture_output=True, text=True).stdout.split("\n")
        assert log[:2] == ["feat: x", "workspace baseline"]
        self._parent_untouched(proj, head)
        assert git_manager.ensure_workspace_repo(str(ws)) != baseline  # idempotent: HEAD moved

    def test_without_repo_git_never_reaches_parent(self, nested):
        from agents.coding import git_manager
        proj, ws, head = nested
        (ws / "lru.py").write_text("code\n")
        git_manager.commit_changes("t1", str(ws))   # must not commit into proj
        r = sandbox.run("git status --porcelain", cwd=str(ws))
        # On Windows the parent isn't even visible: "failed to stat '..'".
        assert r.returncode != 0 and ("not a git repository" in r.stderr.lower()
                                      or "failed to stat" in r.stderr.lower())
        self._parent_untouched(proj, head)


# --------------------------------------------------------------------------- execution
class TestRun:
    def test_list_command_is_not_shell_parsed(self, tmp_path):
        text = 'a "b" & echo `c` $(d) %PATH%'
        r = sandbox.run([sys.executable, "-c", "import sys;print(sys.argv[1])", text],
                        cwd=str(tmp_path), trusted=True)
        assert r.stdout.strip() == text

    @pytest.mark.skipif(os.name != "nt", reason="Windows only")
    def test_windows_python3_and_chaining(self, tmp_path):
        r = sandbox.run("echo one&& python3 -c \"print('two')\"", cwd=str(tmp_path), trusted=True)
        assert r.stdout.split() == ["one", "two"], r.stderr

    @pytest.mark.skipif(os.name != "nt", reason="Windows only")
    def test_windows_timeout_kills_child_processes(self, tmp_path):
        (tmp_path / "child.py").write_text(
            "import time\ntime.sleep(4)\nopen('survived', 'w').close()\n")
        started = time.time()
        with pytest.raises(subprocess.TimeoutExpired):
            sandbox.run("python child.py", cwd=str(tmp_path), timeout=1, trusted=True)
        assert time.time() - started < 4
        time.sleep(4)
        assert not (tmp_path / "survived").exists()
