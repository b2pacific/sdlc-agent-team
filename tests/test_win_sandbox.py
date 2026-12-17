"""Windows AppContainer backend: real commands, real escape attempts.

Nothing is mocked except where a test says so; every command below runs in an
actual container.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

import config
from utils import sandbox, win_sandbox

pytestmark = pytest.mark.skipif(not sandbox.status().active, reason="AppContainer unavailable")


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    (root / "b" / "secret.txt").write_text("B-SECRET")
    (tmp_path / "outside.txt").write_text("OUTSIDE")
    monkeypatch.setattr(config, "WORKSPACE_DIR", str(root))
    monkeypatch.setattr(config, "REPO_CACHE_DIR", str(root / "_repo_cache"))
    monkeypatch.setattr(config, "SANDBOX_STATE_DIR", str(root / "_sandbox"))
    yield root / "a"
    for name in ("a", "b"):
        sandbox.remove_state(str(root / name))


def sh(ws, command, timeout=60):
    return sandbox.run(command, str(ws), timeout=timeout)


def py(ws, code, timeout=60):
    (ws / "_t.py").write_text(code)
    return sh(ws, "python _t.py", timeout)


# ------------------------------------------------------------------ files

def test_workspace_is_usable(ws):
    assert sh(ws, "echo hi> f.txt && type f.txt").stdout.strip() == "hi"
    assert "f.txt" in sh(ws, "dir /b").stdout
    assert sh(ws, "del f.txt").returncode == 0 and not (ws / "f.txt").exists()


def test_cannot_read_or_write_outside(ws):
    outside = ws.parent.parent / "outside.txt"
    r = py(ws, f"""
import os
for p in {[str(outside), str(ws.parent / 'b' / 'secret.txt'), os.path.join(config.BASE_DIR, 'config.py'), os.path.expanduser('~')]!r}:
    try:
        os.listdir(p) if os.path.isdir(p) else open(p).read()
        print('READ', p)
    except OSError: print('blocked')
for p in {[str(outside), os.path.join(os.path.expanduser('~'), 'sbx-escape.txt')]!r}:
    try: open(p, 'a').write('x'); print('WROTE', p)
    except OSError: print('blocked')
""")
    assert r.stdout.split() == ["blocked"] * 5 + ["blocked"], r.stdout + r.stderr
    assert outside.read_text() == "OUTSIDE"


def test_other_task_cannot_enter_after_both_ran(ws):
    sh(ws, "echo mine> mine.txt")
    r = sh(ws.parent / "b", r"type ..\a\mine.txt")
    assert r.returncode != 0 and "mine" not in r.stdout


def test_link_to_outside_gives_no_access(ws):
    sh(ws, f'mklink /J out "{ws.parent.parent}"')
    assert "OUTSIDE" not in sh(ws, r"type out\outside.txt").stdout


def test_git_link_cannot_trick_us_into_opening_the_target(ws):
    """.git -> somewhere private, so that protecting it would grant access."""
    private = ws.parent.parent / "private"
    private.mkdir()
    (private / "config").write_text("PRIVATE")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(ws / ".git"), str(private)], check=True,
                   capture_output=True)
    r = sh(ws, r"type .git\config")
    assert r.returncode == 126 and "PRIVATE" not in r.stdout
    (ws / ".git").rmdir()
    (ws / ".git").write_text(f"gitdir: {private}")  # worktree-style pointer
    r = sh(ws, f'type "{private}\\config"')
    assert r.returncode != 0 and "PRIVATE" not in r.stdout


@pytest.mark.parametrize("folder", [config.BASE_DIR, os.path.expanduser("~")])
def test_refuses_to_open_folders_holding_secrets(folder):
    r = sandbox.run("echo ran", folder)
    assert r.returncode == 126 and "ran" not in r.stdout


def test_git_config_and_hooks_are_read_only_but_git_works(ws):
    (ws / "f.txt").write_text("x")
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    r = py(ws, """
import os
for p in ('.git/config', '.git/hooks/pre-commit'):
    try: open(p, 'a').write('x'); print('WROTE', p)
    except OSError: print('blocked')
for p in ('.git/config', '.git/hooks', '.git'):
    try: os.rename(p, 'moved'); print('MOVED', p)
    except OSError: print('blocked')
""")
    assert r.stdout.split() == ["blocked"] * 5, r.stdout + r.stderr
    assert sh(ws, 'icacls .git\\config /grant *S-1-1-0:F').returncode != 0
    r = sh(ws, "git add f.txt && git commit -qm msg && git log --format=%s")
    assert r.stdout.strip() == "msg", r.stderr
    # The host editing the config swaps the file, which must not reopen it.
    subprocess.run(["git", "-C", str(ws), "config", "a.b", "c"], check=True)
    assert sh(ws, "echo x>> .git\\config").returncode != 0


# ---------------------------------------------------------------- network

def test_host_localhost_and_direct_internet_blocked(ws):
    srv = socket.create_server(("127.0.0.1", 0))
    try:
        r = py(ws, f"""
import socket
for a in (('127.0.0.1', {srv.getsockname()[1]}), ('1.1.1.1', 443)):
    try: socket.create_connection(a, 4); print('REACHED', a)
    except OSError: print('blocked')
""")
    finally:
        srv.close()
    assert r.stdout.split() == ["blocked", "blocked"], r.stdout + r.stderr


def test_own_localhost_server_survives_its_command(ws):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    started = time.time()
    sh(ws, f"start /b python -m http.server {port} --bind 127.0.0.1 >nul 2>&1")
    assert time.time() - started < 20  # didn't wait for the server to exit
    r = py(ws, f"""
import time, urllib.request
for _ in range(20):
    try: print(urllib.request.urlopen('http://127.0.0.1:{port}/', timeout=2).status); break
    except OSError: time.sleep(.25)
""")
    assert r.stdout.strip() == "200"
    # The task's run ending stops it, so the port is free for the next task;
    # installed packages stay and the workspace still works afterwards.
    state = sandbox.state_dir(str(ws))
    sandbox.stop_processes(str(ws))
    time.sleep(0.5)
    socket.create_server(("127.0.0.1", port)).close()
    assert os.path.isdir(state)
    assert sh(ws, "echo again").stdout.strip() == "again"


def test_allowlist_proxy_is_reached_and_enforced(ws, monkeypatch):
    """Through relay and pipe to the real proxy; only the upstream is local."""
    from utils import egress_proxy
    upstream = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = upstream.accept()
        conn.recv(65536)
        body = b"z" * 300_000
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        conn.close()
    threading.Thread(target=serve, daemon=True).start()

    real = socket.create_connection

    def connect(addr, *a, **k):
        return real(upstream.getsockname() if addr[0] == "pypi.org" else addr, *a, **k)
    monkeypatch.setattr(egress_proxy.socket, "create_connection", connect)
    r = py(ws, """
import urllib.request, urllib.error
print(len(urllib.request.urlopen('http://pypi.org/x', timeout=20).read()))
try: urllib.request.urlopen('http://example.com/', timeout=20); print('REACHED')
except urllib.error.HTTPError as e: print(e.code)
""")
    upstream.close()
    assert r.stdout.split() == ["300000", "403"], r.stdout + r.stderr


def test_network_none_has_no_proxy(ws, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_NETWORK", "none")
    r = py(ws, "import os; print(os.environ.get('HTTPS_PROXY'))")
    assert r.stdout.strip() == "None"


# -------------------------------------------------------------- processes

def test_timeout_kills_orphaned_grandchildren(ws):
    code = ("import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', \"import time\\nfor i in range(40):\\n"
            " open('tick','a').write('x'); time.sleep(.1)\"])\n"
            "import time; time.sleep(60)\n")
    with pytest.raises(subprocess.TimeoutExpired):
        py(ws, code, timeout=3)
    size = (ws / "tick").stat().st_size
    time.sleep(1)
    assert size and (ws / "tick").stat().st_size == size


def test_exit_code_stderr_and_missing_program(ws):
    r = sh(ws, "echo bad 1>&2 & exit 7")
    assert (r.returncode, r.stdout, r.stderr.strip()) == (7, "", "bad")
    with pytest.raises(FileNotFoundError):
        sandbox.run(["no-such-program-xyz"], str(ws))


def test_setup_failure_never_runs_unconfined(ws, monkeypatch):
    def fail(*a):
        raise win_sandbox.SandboxError("nope")
    monkeypatch.setattr(win_sandbox, "_grant", fail)
    r = sandbox.run(["cmd", "/c", "echo ran> marker"], str(ws), trusted=True)
    assert r.returncode == 126 and not (ws / "marker").exists()


def test_python_temp_multiprocessing_and_asyncio(ws):
    r = py(ws, """
import asyncio, multiprocessing, sys, tempfile, pathlib
def sq(x): return x * x
async def child():
    p = await asyncio.create_subprocess_exec(sys.executable, '-c', 'print(7)', stdout=-1)
    return (await p.communicate())[0].strip().decode()
if __name__ == '__main__':
    (pathlib.Path(tempfile.mkdtemp()) / 'x').write_text('1')
    with multiprocessing.Pool(2) as p: print(sum(p.map(sq, [1, 2, 3])))
    print(asyncio.run(child()))
""")
    assert r.stdout.split() == ["14", "7"], r.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_node_modules_links_and_child_processes(ws):
    real = ws / "store" / "dep"
    real.mkdir(parents=True)
    (real / "index.js").write_text("module.exports = __dirname")
    (ws / "node_modules").mkdir()
    sh(ws, r"mklink /J node_modules\dep store\dep")
    (ws / "m.js").write_text(
        "const c = require('child_process');\n"
        "if (process.argv[2]) { process.send('ipc'); process.exit(); }\n"
        "console.log(require('path').basename(require('path').dirname(require('dep'))));\n"
        "console.log(c.execSync('echo sync').toString().trim());\n"
        "c.fork(__filename, ['x']).on('message', (m) => console.log(m));\n")
    r = sh(ws, "node m.js")
    assert r.stdout.split() == ["store", "sync", "ipc"], r.stdout + r.stderr


# ---------------------------------------------------------------- helpers

def test_shell_command_rewrites_only_command_positions():
    cmd = win_sandbox.shell_command
    assert "filecmd.py" in cmd("cd x && dir /b") and '" del  a' in cmd("del a")
    for untouched in ("echo dir", "mkdir dir", "git dir", "dir.exe x", "python del.py"):
        assert "filecmd.py" not in cmd(untouched)
    assert '"C:\\x\\p.exe" -V' in cmd("C:\\x\\p.exe -V")


def test_unknown_node_build_is_left_alone(tmp_path):
    exe = tmp_path / "node.exe"
    exe.write_bytes(b"something else")
    win_sandbox._patch_node(str(exe))
    assert exe.read_bytes() == b"something else"
    assert len(win_sandbox._NODE_PIPE) == len(win_sandbox._NODE_LOCAL_PIPE)
