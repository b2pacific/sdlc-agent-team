"""OS-level sandbox for shell commands chosen or written by agents.

``utils/command_policy`` decides *whether* a command may run and
``utils/safe_env`` strips credentials from its environment. This module limits
*what the running process can touch*, so a command that slips past the policy
(or a build script, test or git hook it triggers) is still confined.

Backends: macOS Seatbelt (``sandbox-exec``) and Windows AppContainer
(``utils/win_sandbox``); ``COMMAND_SANDBOX=auto`` picks the one for this OS.
There is no Linux backend yet, so with ``SANDBOX_REQUIRED=true`` (the default)
agent commands are refused there rather than run unconfined.

The Seatbelt profile (the Windows rules are described in ``win_sandbox``):

- **Writes** only to the command's workspace, a per-workspace state dir
  (pip/npm/go/cargo/gem install locations are redirected there), temp dirs,
  ``/dev`` and toolchain download caches (``~/Library/Caches``, ``~/.cache``,
  ``~/go/pkg/mod``, ``~/.npm``, ``~/.m2/repository``, gradle and cargo caches).
  Inside an existing repo, ``.git/config`` and ``.git/hooks`` stay read-only,
  so an agent cannot plant hooks, filters or ``fsmonitor`` commands.
- **Reads** everywhere except credential stores (SSH, cloud CLIs, gh, netrc,
  package-registry tokens, keychains, browser profiles, shell history, Claude
  and other assistant configs), this project's ``.env`` / ``.chat_secret`` /
  task DB, and other tasks' workspaces.
- **Network** per ``SANDBOX_NETWORK``: ``allowlist`` permits localhost only and
  points ``HTTP(S)_PROXY`` at ``utils/egress_proxy`` which enforces
  ``SANDBOX_ALLOWED_DOMAINS``; ``none`` permits localhost only; ``open``
  allows everything. The chat server's port is always blocked.

Each command runs in its own session; on timeout the whole process group is
killed, so a hung server or watcher it started doesn't outlive the deadline.
(Background processes that a command deliberately leaves running after it
exits normally are not killed; agents rely on that to start a server in one
command and probe it in the next.)
"""
from __future__ import annotations

import hashlib
import locale
import logging
import os
import re
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass

logger = logging.getLogger(__name__)

SANDBOX_EXEC = "/usr/bin/sandbox-exec"


@dataclass(frozen=True)
class SandboxStatus:
    backend: str          # "seatbelt" | "appcontainer" | "none"
    active: bool          # commands will run confined
    refuse: bool          # commands must be refused (required but unavailable)
    reason: str = ""


_status_lock = threading.Lock()
_status: SandboxStatus | None = None


def _probe_seatbelt() -> tuple[bool, str]:
    if sys.platform != "darwin":
        return False, "Seatbelt is macOS-only"
    if not os.path.exists(SANDBOX_EXEC):
        return False, f"{SANDBOX_EXEC} not found"
    try:
        r = subprocess.run(
            [SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"sandbox-exec probe failed: {e}"
    if r.returncode != 0:
        return False, f"sandbox-exec probe failed: {r.stderr.strip()[:200]}"
    return True, ""


def _probe_appcontainer() -> tuple[bool, str]:
    if os.name != "nt":
        return False, "AppContainer is Windows-only"
    from utils import win_sandbox
    return win_sandbox.probe()


def status(refresh: bool = False) -> SandboxStatus:
    """Resolve (and cache) which backend agent commands run under."""
    global _status
    with _status_lock:
        if _status is not None and not refresh:
            return _status
        from config import COMMAND_SANDBOX, SANDBOX_REQUIRED
        mode = COMMAND_SANDBOX
        if mode == "off":
            _status = SandboxStatus("none", False, False, "COMMAND_SANDBOX=off")
        elif mode in ("auto", "seatbelt", "appcontainer"):
            backend = mode if mode != "auto" else (
                "appcontainer" if os.name == "nt" else "seatbelt")
            ok, why = (_probe_appcontainer if backend == "appcontainer" else _probe_seatbelt)()
            if ok:
                _status = SandboxStatus(backend, True, False)
            else:
                _status = SandboxStatus(
                    "none", False, SANDBOX_REQUIRED,
                    f"no sandbox backend available ({why})",
                )
        else:
            _status = SandboxStatus(
                "none", False, True, f"unknown COMMAND_SANDBOX={mode!r}",
            )
        return _status


def log_startup_status() -> SandboxStatus:
    st = status(refresh=True)
    from config import SANDBOX_NETWORK
    if st.active:
        logger.info("Command sandbox: %s (network=%s)", st.backend, SANDBOX_NETWORK)
    elif st.refuse:
        logger.error(
            "Command sandbox REQUIRED but unavailable: %s. Agent shell commands "
            "will be refused. Set SANDBOX_REQUIRED=false to run them unconfined.",
            st.reason,
        )
    else:
        logger.warning(
            "Command sandbox disabled (%s): agent commands run unconfined "
            "(policy + scrubbed env still apply).", st.reason,
        )
    return st


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _real(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path))


def _state_path(workspace: str) -> str:
    from config import SANDBOX_STATE_DIR
    key = hashlib.sha256(_real(workspace).encode()).hexdigest()[:16]
    return os.path.join(_real(SANDBOX_STATE_DIR), key)


def state_dir(workspace: str) -> str:
    """Per-workspace dir for redirected installs (outside the repo tree)."""
    path = _state_path(workspace)
    os.makedirs(path, exist_ok=True)
    os.utime(path)      # utils/cleanup.py deletes the ones nothing uses any more
    return path


def stop_processes(workspace: str) -> None:
    """Stop whatever a finished run left running in *workspace*'s sandbox
    (dev servers started in the background, the proxy relay). Installed
    packages stay. Windows only: elsewhere nothing is tracked."""
    if os.name == "nt":
        from utils import win_sandbox
        win_sandbox.forget(_state_path(workspace))


def remove_state(workspace: str) -> None:
    """Delete a workspace's install state (called when the workspace is wiped)."""
    remove_state_path(_state_path(workspace))


def remove_state_path(path: str) -> None:
    import shutil
    if os.name == "nt":
        from utils import win_sandbox
        win_sandbox.forget(path)
    for folder, _, _ in os.walk(path):      # Go makes its module folders read-only
        try:
            os.chmod(folder, 0o700)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


_HOME_SECRETS = [
    ".ssh", ".aws", ".azure", ".config/gcloud", ".kube", ".docker", ".gnupg",
    ".netrc", ".git-credentials", ".config/git/credentials", ".config/gh",
    ".config/hub", ".npmrc", ".yarnrc", ".yarnrc.yml", ".pypirc",
    ".m2/settings.xml", ".m2/settings-security.xml", ".gradle/gradle.properties",
    ".cargo/credentials", ".cargo/credentials.toml", ".gem/credentials",
    ".terraform.d", ".vault-token", ".password-store", ".config/op",
    ".claude", ".claude.json", ".config/claude", ".codex", ".config/openai",
    ".ai-agents", ".zsh_history", ".bash_history", ".python_history",
    ".node_repl_history", ".psql_history", ".mysql_history", ".lesshst",
    "Library/Keychains", "Library/Cookies", "Library/Safari", "Library/Mail",
    "Library/Messages", "Library/Accounts", "Library/Group Containers",
    "Library/Containers", "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox", "Library/Application Support/Arc",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Microsoft Edge",
    "Library/Application Support/Slack", "Library/Application Support/Claude",
    "Library/Application Support/1Password",
]

_HOME_WRITABLE_CACHES = [
    "Library/Caches", ".cache", "go/pkg/mod", ".npm", ".m2/repository",
    ".gradle/caches", ".gradle/wrapper", ".gradle/daemon", ".gradle/native",
    ".gradle/.tmp", ".cargo/registry", ".cargo/git", ".yarn/berry/cache",
    "Library/pnpm/store",
]


def _deny_read_paths() -> list[str]:
    from config import (
        BASE_DIR, DB_PATH, GOOGLE_CREDENTIALS_PATH, GOOGLE_TOKEN_PATH,
        SANDBOX_DENY_READ_EXTRA,
    )
    home = _real("~")
    paths = [os.path.join(home, p) for p in _HOME_SECRETS]
    paths += [
        os.path.join(_real(BASE_DIR), ".env"),
        os.path.join(_real(BASE_DIR), ".chat_secret"),
        _real(DB_PATH), _real(DB_PATH) + "-wal", _real(DB_PATH) + "-shm",
        _real(GOOGLE_CREDENTIALS_PATH), _real(GOOGLE_TOKEN_PATH),
        "/Library/Keychains",
    ]
    paths += [_real(p) for p in SANDBOX_DENY_READ_EXTRA]
    return paths


def _git_dir(workspace: str) -> str | None:
    dot_git = os.path.join(workspace, ".git")
    if os.path.isdir(dot_git):
        return dot_git
    if os.path.isfile(dot_git):  # worktree / submodule: "gitdir: <path>"
        try:
            with open(dot_git) as f:
                line = f.read().strip()
            if line.startswith("gitdir:"):
                target = line.split(":", 1)[1].strip()
                if not os.path.isabs(target):
                    target = os.path.join(workspace, target)
                return _real(target)
        except OSError:
            return None
    return None


def _write_paths(workspace: str, state: str) -> list[str]:
    import tempfile
    from config import SANDBOX_ALLOW_WRITE_EXTRA
    home = _real("~")
    paths = [
        workspace, state, "/dev",
        _real("/tmp"), _real("/var/tmp"), _real(tempfile.gettempdir()),
        _real("/private/var/folders"),
    ]
    paths += [os.path.join(home, p) for p in _HOME_WRITABLE_CACHES]
    gd = _git_dir(workspace)
    if gd and not gd.startswith(workspace + os.sep):
        paths.append(gd)  # worktree whose git dir lives elsewhere
    paths += [_real(p) for p in SANDBOX_ALLOW_WRITE_EXTRA]
    return paths


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

def _q(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_profile(workspace: str) -> str:
    """Seatbelt profile for one command. Later rules override earlier ones."""
    from config import CHAT_PORT, REPO_CACHE_DIR, SANDBOX_NETWORK, WORKSPACE_DIR
    workspace = _real(workspace)
    state = state_dir(workspace)
    lines = ["(version 1)", "(allow default)"]

    # --- reads -----------------------------------------------------------
    ws_root = _real(WORKSPACE_DIR)
    lines.append(f"(deny file-read* (subpath {_q(ws_root)}))")  # other tasks
    for p in _deny_read_paths():
        lines.append(f"(deny file-read* (subpath {_q(p)}))")
    for p in (workspace, state, _real(REPO_CACHE_DIR)):
        lines.append(f"(allow file-read* (subpath {_q(p)}))")
    # Ancestors of the workspace must stay listable (getcwd, path walks).
    lines.append(f"(allow file-read-metadata (subpath {_q(ws_root)}))")

    # --- writes ----------------------------------------------------------
    lines.append("(deny file-write*)")
    for p in _write_paths(workspace, state):
        lines.append(f"(allow file-write* (subpath {_q(p)}))")
    gd = _git_dir(workspace)
    if gd:
        lines.append(f"(deny file-write* (literal {_q(os.path.join(gd, 'config'))}))")
        lines.append(f"(deny file-write* (subpath {_q(os.path.join(gd, 'hooks'))}))")
    # Secrets stay unwritable even if they sit under a writable root.
    for p in _deny_read_paths():
        lines.append(f"(deny file-write* (subpath {_q(p)}))")

    # --- network ---------------------------------------------------------
    if SANDBOX_NETWORK != "open":
        lines.append("(deny network-outbound)")
        lines.append('(allow network-outbound (remote ip "localhost:*"))')
        lines.append('(allow network-outbound (remote unix-socket))')
    lines.append(f'(deny network-outbound (remote ip "localhost:{int(CHAT_PORT)}"))')
    # Sockets that hand out host-level power or credentials: container
    # engines (root-equivalent) and SSH / password-manager agents.
    for rx in (r"docker\.sock$", r"podman\.sock$", r"containerd\.sock$",
               r"/Listeners$", r"agent\.sock$", r"ssh-agent", r"/S\.gpg-agent"):
        lines.append(f'(deny network-outbound (remote unix-socket (path-regex #"{rx}")))')
    # Keychain access via securityd, regardless of file permissions.
    lines.append('(deny mach-lookup (global-name "com.apple.SecurityServer"))')
    return "\n".join(lines) + "\n"


def with_git_ceiling(env: dict, workspace: str) -> dict:
    """Stop git discovering the orchestrator's own repo from a task workspace.

    Internal task workspaces sit inside the orchestrator's checkout. A
    workspace without its own ``.git`` would otherwise resolve to that repo.
    """
    from config import WORKSPACE_DIR
    ws_root = _real(WORKSPACE_DIR)
    if _real(workspace).startswith(ws_root + os.sep):
        env["GIT_CEILING_DIRECTORIES"] = ws_root
    return env


def sandbox_env(base_env: dict, workspace: str, proxy_port: int | None) -> dict:
    """Environment additions: proxy + install locations redirected into state."""
    state = state_dir(workspace)
    env = with_git_ceiling(dict(base_env), workspace)
    env.update({
        "PYTHONUSERBASE": os.path.join(state, "pyuser"),
        "npm_config_prefix": os.path.join(state, "npm-global"),
        "GOBIN": os.path.join(state, "gobin"),
        # Go keeps its checksum-database state in GOPATH/pkg/sumdb and refuses to
        # download modules when it can't write there. Give each task its own, and
        # keep sharing the module cache, which is writable.
        "GOPATH": os.path.join(state, "gopath"),
        "GOMODCACHE": env.get("GOMODCACHE") or os.path.join(_real("~"), "go", "pkg", "mod"),
        "CARGO_INSTALL_ROOT": os.path.join(state, "cargo"),
        "GEM_HOME": os.path.join(state, "gem"),
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        # Installs land in PYTHONUSERBASE above, so pip's guard for the system
        # Python (PEP 668) protects nothing here and only makes agents build venvs.
        "PIP_BREAK_SYSTEM_PACKAGES": "1",
    })
    # Executables installed into those redirected locations (pytest, black,
    # npm -g CLIs, go install binaries ...) must be runnable by name. Without
    # this, `pip install pytest` succeeded but `pytest ...` was "command not
    # found", and every verifier oracle failed.
    bins = [os.path.join(state, d) for d in (
        "pyuser/bin", "npm-global/bin", "gobin", "cargo/bin", "gem/bin",
    )]
    env["PATH"] = os.pathsep.join(bins + [env.get("PATH", os.defpath)])
    return _with_proxy(env, proxy_port) if proxy_port else env


def _with_proxy(env: dict, proxy_port: int) -> dict:
    url = f"http://127.0.0.1:{proxy_port}"
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                "ALL_PROXY", "all_proxy", "npm_config_proxy",
                "npm_config_https_proxy"):
        env[key] = url
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    java = (f"-Dhttp.proxyHost=127.0.0.1 -Dhttp.proxyPort={proxy_port} "
            f"-Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort={proxy_port} "
            f"-Dhttp.nonProxyHosts=localhost|127.0.0.1")
    env["MAVEN_OPTS"] = (env.get("MAVEN_OPTS", "") + " " + java).strip()
    env["GRADLE_OPTS"] = (env.get("GRADLE_OPTS", "") + " " + java).strip()
    return env


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

# python.org / Store installs on Windows have no python3.exe; the name resolves to
# a stub that only prints "Python was not found". Agents write python3 by habit.
_WIN_PYTHON3 = re.compile(r"(^|[;&|(]\s*)python3(?=\s|$)")


def _kill_group(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       capture_output=True)
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _workspace_root(cwd: str) -> str:
    """The task workspace *cwd* is in, or *cwd* itself outside WORKSPACE_DIR."""
    from config import WORKSPACE_DIR
    cwd, root = _real(cwd), _real(WORKSPACE_DIR)
    if cwd.startswith(root + os.sep):
        name, *rest = cwd[len(root) + 1:].split(os.sep)
        if name == "_checkouts" and rest:       # utils/checkout.py
            return os.path.join(root, name, rest[0])
        if not name.startswith("_"):  # _repo_cache, _sandbox: not task workspaces
            return os.path.join(root, name)
    return cwd


def _run_windows(command: str | list, cwd: str, timeout: float | None, env: dict,
                 proxy_port: int | None, workspace: str | None = None
                 ) -> subprocess.CompletedProcess:
    from config import SANDBOX_NETWORK
    from utils import win_sandbox
    if isinstance(command, list):
        cmdline, encoding = subprocess.list2cmdline(command), "utf-8"
    else:
        cmdline = win_sandbox.shell_command(_WIN_PYTHON3.sub(r"\1python", command))
        encoding = locale.getpreferredencoding(False)
    workspace = _workspace_root(workspace or cwd)
    try:
        code, out, err = win_sandbox.run(
            cmdline, _real(cwd), workspace, state_dir(workspace),
            sandbox_env(env, workspace, None), SANDBOX_NETWORK, proxy_port, _with_proxy, timeout)
    except win_sandbox.SandboxError as e:
        # Never fall back to running unconfined.
        return subprocess.CompletedProcess(command, 126, "", f"Refused by the sandbox: {e}")
    out, err = (b.decode(encoding, "replace").replace("\r\n", "\n") for b in (out, err))
    if code is None:
        raise subprocess.TimeoutExpired(command, timeout, output=out, stderr=err)
    return subprocess.CompletedProcess(command, code, out, err)


def run(command: str | list, cwd: str, timeout: float | None = None,
        env: dict | None = None, trusted: bool = False,
        workspace: str | None = None) -> subprocess.CompletedProcess:
    """Run *command* inside the sandbox.

    *workspace* is the task folder whose sandbox to use, when *cwd* is a folder
    outside it that this sandbox may also use (its state dir).

    A string goes through the shell (``/bin/sh -c``, or cmd.exe on Windows); a
    list is executed directly, with no shell parsing of its arguments.

    Mirrors ``subprocess.run(command, shell=True, capture_output=True,
    text=True, cwd=cwd, timeout=timeout, env=env)``: returns a
    ``CompletedProcess`` and raises ``subprocess.TimeoutExpired`` after
    killing the whole process group. When the sandbox is required but
    unavailable, returns exit code 126 without running anything, unless
    ``trusted`` is set: the orchestrator's own fixed commands (local git ops)
    then still run, unconfined but with the caller's credential-free env.
    """
    from utils.safe_env import scrubbed_env
    from config import SANDBOX_ALLOWED_DOMAINS, SANDBOX_NETWORK

    st = status()
    if st.refuse and not trusted:
        return subprocess.CompletedProcess(
            command, 126, "",
            f"Refused: agent commands must run in a sandbox, but {st.reason}. "
            f"(Operator: install/enable a backend or set SANDBOX_REQUIRED=false.)",
        )
    base = env if env is not None else scrubbed_env()
    if st.active:
        proxy_port = None
        if SANDBOX_NETWORK == "allowlist":
            from utils import egress_proxy
            proxy_port = egress_proxy.start(SANDBOX_ALLOWED_DOMAINS)
        if st.backend == "appcontainer":
            return _run_windows(command, cwd, timeout, base, proxy_port, workspace)
        full_env = sandbox_env(base, workspace or cwd, proxy_port)
        argv = [SANDBOX_EXEC, "-p", build_profile(workspace or cwd)]
    else:
        full_env = with_git_ceiling(dict(base), workspace or cwd)
        argv = []

    shell = False
    if isinstance(command, list):
        argv += command
    elif os.name == "nt":
        argv, shell = _WIN_PYTHON3.sub(r"\1python", command), True
    else:
        argv += ["/bin/sh", "-c", command]

    proc = subprocess.Popen(
        argv, shell=shell, cwd=cwd, env=full_env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True,
        # Lists are the orchestrator's own git calls: git speaks UTF-8 everywhere,
        # while Windows would decode it with the legacy code page.
        encoding="utf-8" if isinstance(command, list) else None,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        out, err = proc.communicate()
        raise subprocess.TimeoutExpired(argv, timeout, output=out, stderr=err)
    return subprocess.CompletedProcess(command, proc.returncode, out, err)
