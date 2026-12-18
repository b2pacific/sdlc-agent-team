"""Windows backend for ``utils/sandbox``: AppContainer, the isolation Windows
uses for Store apps. Needs no admin rights and no extra software.

Each workspace gets its own container identity (a SID). A process in it can
open a file only if that file's permissions name the container, so everything
not granted here is invisible, including the rest of the user's profile:

- read/write: the workspace and its state dir (home, temp, pip/npm installs)
- read only:  toolchains (Python, Node, Go, SANDBOX_TOOL_DIRS), the repo cache,
              and ``.git/config`` + ``.git/hooks`` of an existing repo
- Windows itself and most of Program Files are readable by every container

Network: containers can't reach the host's localhost or the internet unless
given a capability. ``open`` grants it; ``allowlist`` runs a small relay inside
the container that reaches ``utils/egress_proxy`` over a named pipe.

Toolchains in the user's profile get one extra read-only permission entry, for a
"capability" SID only these containers hold. Where we may not change permissions
(Program Files) the toolchain is copied into SANDBOX_TOOLS_CACHE instead. Node is
always copied, because its copy needs a small patch (``_patch_node``).

Known limits: Git Bash tools (``sh``, ``grep``, ``ls``) can't start in a container,
PowerShell's file commands don't work there (they need the drive root), and git
worktrees and submodules, whose data lives outside the workspace, can't be used.
"""
from __future__ import annotations

import ctypes as C
import json
import logging
import msvcrt
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import uuid
from ctypes import wintypes as W

import _winapi
from multiprocessing.connection import PipeConnection

from utils.sandbox_runtime.relay import pump

logger = logging.getLogger(__name__)

P = C.c_void_p
_k32 = C.WinDLL("kernel32", use_last_error=True)
_adv = C.WinDLL("advapi32", use_last_error=True)
_uenv = C.WinDLL("userenv", use_last_error=True)
_kbase = C.WinDLL("kernelbase", use_last_error=True)

RUNTIME_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sandbox_runtime")
_TOOLS_CAPABILITY = "sdlcAgentTools"
_NETWORK_CAPABILITIES = ("internetClient", "internetClientServer", "privateNetworkClientServer")


class _SidAttr(C.Structure):
    _fields_ = [("Sid", P), ("Attributes", W.DWORD)]


class _SecurityCapabilities(C.Structure):
    _fields_ = [("AppContainerSid", P), ("Capabilities", C.POINTER(_SidAttr)),
                ("CapabilityCount", W.DWORD), ("Reserved", W.DWORD)]


class _StartupInfoEx(C.Structure):
    _fields_ = [("cb", W.DWORD), ("lpReserved", W.LPWSTR), ("lpDesktop", W.LPWSTR),
                ("lpTitle", W.LPWSTR), ("dwX", W.DWORD), ("dwY", W.DWORD),
                ("dwXSize", W.DWORD), ("dwYSize", W.DWORD), ("dwXCountChars", W.DWORD),
                ("dwYCountChars", W.DWORD), ("dwFillAttribute", W.DWORD),
                ("dwFlags", W.DWORD), ("wShowWindow", W.WORD), ("cbReserved2", W.WORD),
                ("lpReserved2", P), ("hStdInput", W.HANDLE), ("hStdOutput", W.HANDLE),
                ("hStdError", W.HANDLE), ("lpAttributeList", P)]


class _ProcessInfo(C.Structure):
    _fields_ = [("hProcess", W.HANDLE), ("hThread", W.HANDLE),
                ("pid", W.DWORD), ("tid", W.DWORD)]


class _JobLimits(C.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("PerProcessUserTimeLimit", C.c_int64), ("PerJobUserTimeLimit", C.c_int64),
                ("LimitFlags", W.DWORD), ("MinimumWorkingSetSize", C.c_size_t),
                ("MaximumWorkingSetSize", C.c_size_t), ("ActiveProcessLimit", W.DWORD),
                ("Affinity", C.c_size_t), ("PriorityClass", W.DWORD),
                ("SchedulingClass", W.DWORD), ("IoInfo", C.c_uint64 * 6),
                ("ProcessMemoryLimit", C.c_size_t), ("JobMemoryLimit", C.c_size_t),
                ("PeakProcessMemoryUsed", C.c_size_t), ("PeakJobMemoryUsed", C.c_size_t)]


class _SecurityAttributes(C.Structure):
    _fields_ = [("nLength", W.DWORD), ("lpSecurityDescriptor", P), ("bInheritHandle", W.BOOL)]


def _api(dll, name, restype, *argtypes):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = restype, argtypes
    return fn


_CreateJobObject = _api(_k32, "CreateJobObjectW", W.HANDLE, P, W.LPCWSTR)
_SetJobInfo = _api(_k32, "SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, P, W.DWORD)
_QueryJob = _api(_k32, "QueryInformationJobObject", W.BOOL, W.HANDLE, C.c_int, P, W.DWORD, P)
_AssignJob = _api(_k32, "AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)
_TerminateJob = _api(_k32, "TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
_TerminateProcess = _api(_k32, "TerminateProcess", W.BOOL, W.HANDLE, W.UINT)
_ResumeThread = _api(_k32, "ResumeThread", W.DWORD, W.HANDLE)
_Wait = _api(_k32, "WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
_GetExitCode = _api(_k32, "GetExitCodeProcess", W.BOOL, W.HANDLE, C.POINTER(W.DWORD))
_Close = _api(_k32, "CloseHandle", W.BOOL, W.HANDLE)
_InitAttrs = _api(_k32, "InitializeProcThreadAttributeList", W.BOOL, P, W.DWORD, W.DWORD,
                  C.POINTER(C.c_size_t))
_UpdateAttr = _api(_k32, "UpdateProcThreadAttribute", W.BOOL, P, W.DWORD, C.c_size_t, P,
                   C.c_size_t, P, P)
_DeleteAttrs = _api(_k32, "DeleteProcThreadAttributeList", None, P)
_CreateProcess = _api(_k32, "CreateProcessW", W.BOOL, W.LPCWSTR, W.LPWSTR, P, P, W.BOOL,
                      W.DWORD, P, W.LPCWSTR, P, P)
_SidToString = _api(_adv, "ConvertSidToStringSidW", W.BOOL, P, C.POINTER(P))
_SddlToSd = _api(_adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", W.BOOL,
                 W.LPCWSTR, W.DWORD, C.POINTER(P), P)
_SdToSddl = _api(_adv, "ConvertSecurityDescriptorToStringSecurityDescriptorW", W.BOOL, P,
                 W.DWORD, W.DWORD, C.POINTER(P), P)
_GetNamedSd = _api(_adv, "GetNamedSecurityInfoW", W.DWORD, W.LPCWSTR, C.c_int, W.DWORD,
                   P, P, P, P, C.POINTER(P))
_LocalFree = _api(_k32, "LocalFree", P, P)
_CreateProfile = _api(_uenv, "CreateAppContainerProfile", C.c_long, W.LPCWSTR, W.LPCWSTR,
                      W.LPCWSTR, P, W.DWORD, C.POINTER(P))
_DeleteProfile = _api(_uenv, "DeleteAppContainerProfile", C.c_long, W.LPCWSTR)
_DeriveSid = _api(_uenv, "DeriveAppContainerSidFromAppContainerName", C.c_long, W.LPCWSTR,
                  C.POINTER(P))
_DeriveCapability = _api(_kbase, "DeriveCapabilitySidsFromName", W.BOOL, W.LPCWSTR,
                         C.POINTER(P), C.POINTER(W.DWORD), C.POINTER(P), C.POINTER(W.DWORD))


class SandboxError(RuntimeError):
    """The container could not be set up; the command must not run."""


def _check(ok) -> None:
    if not ok:
        raise C.WinError(C.get_last_error())


# ---------------------------------------------------------------------------
# Identities
# ---------------------------------------------------------------------------

_lock = threading.RLock()
_sids: dict[str, int] = {}  # cached for the process lifetime, never freed


def _container_sid(name: str) -> int:
    """SID of container *name*, registering the container on first use."""
    with _lock:
        if name not in _sids:
            sid = P()
            hr = _CreateProfile(name, name, "SDLC agent command sandbox", None, 0, C.byref(sid))
            if hr & 0xFFFFFFFF == 0x800700B7:  # already exists
                hr = _DeriveSid(name, C.byref(sid))
            if hr:
                raise SandboxError(f"CreateAppContainerProfile failed ({hr & 0xFFFFFFFF:#x})")
            _sids[name] = sid.value
        return _sids[name]


def _capability_sid(name: str) -> int:
    with _lock:
        key = "cap:" + name
        if key not in _sids:
            groups, ng, caps, nc = P(), W.DWORD(), P(), W.DWORD()
            _check(_DeriveCapability(name, C.byref(groups), C.byref(ng), C.byref(caps), C.byref(nc)))
            _sids[key] = C.cast(caps, C.POINTER(P))[0]
        return _sids[key]


def _sid_str(sid: int) -> str:
    out = P()
    _check(_SidToString(sid, C.byref(out)))
    try:
        return C.wstring_at(out.value)
    finally:
        _LocalFree(out)


def _tools_sid() -> str:
    return _sid_str(_capability_sid(_TOOLS_CAPABILITY))


# ---------------------------------------------------------------------------
# File permissions
# ---------------------------------------------------------------------------

def _aces(path: str, sid: str) -> list[tuple[str, str]]:
    """(flags, rights) of every permission entry *path* has for *sid*."""
    sd, text = P(), P()
    err = _GetNamedSd(path, 1, 4, None, None, None, None, C.byref(sd))  # file, DACL
    if err:
        raise C.WinError(err)
    try:
        _check(_SdToSddl(sd, 1, 4, C.byref(text), None))
        sddl = C.wstring_at(text.value)
        _LocalFree(text)
    finally:
        _LocalFree(sd)
    return [(f, r) for f, r, s in re.findall(r"\(A;(\w*);(\w*);[^;]*;[^;]*;([^;)]+)\)", sddl)
            if s == sid]


def _icacls(path: str, *args: str) -> None:
    r = subprocess.run(["icacls", path, *args, "/Q"], capture_output=True, text=True,
                       errors="replace", stdin=subprocess.DEVNULL)
    if r.returncode:
        raise SandboxError(f"could not set permissions on {path}: "
                           f"{(r.stderr or r.stdout).strip()[:200]}")


def _grant(path: str, sid: str, rights: str) -> None:
    """Give *sid* inheritable *rights* on *path* unless it already has an entry."""
    if not _aces(path, sid):
        _icacls(path, "/grant", f"*{sid}:(OI)(CI){rights}")


def _check_workspace(workspace: str) -> None:
    """Refuse folders so broad that opening them would expose secrets."""
    from config import BASE_DIR
    for private in (BASE_DIR, os.path.expanduser("~")):
        private = os.path.normcase(os.path.realpath(private))
        own = os.path.normcase(workspace).rstrip(os.sep) + os.sep
        if (private + os.sep).startswith(own):
            raise SandboxError(f"{workspace} contains private files ({private}), so it "
                               "can't be opened to agent commands")


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


_READ_ONLY = [("", "0x1200a9")]


def _restrict(path: str, sid: str, *grants: str) -> None:
    """Replace what *path* inherited for *sid* with exactly *grants*."""
    _icacls(path, "/inheritance:d")
    _icacls(path, "/remove:g", f"*{sid}")
    _icacls(path, "/grant:r", *[f"*{sid}:{g}" for g in grants])


def _protect_git(workspace: str, sid: str) -> None:
    """Make .git/config and .git/hooks read-only, and .git itself unmovable.

    Checked before every command: git replaces ``config`` when it edits it, and
    the new file inherits write access again. Links are refused because an agent
    could point ``.git`` elsewhere and have us hand out access to the target.
    A ``.git`` *file* (worktree) names a directory the agent could have chosen,
    so nothing outside the workspace is opened for it and git will not work there.
    """
    git = os.path.join(workspace, ".git")
    config, hooks = os.path.join(git, "config"), os.path.join(git, "hooks")
    if not os.path.lexists(git) or os.path.isfile(git):
        return
    if any(_is_link(p) for p in (git, config, hooks)):
        raise SandboxError(f"{git} contains a link where git metadata should be")
    if any("ID" in f for f, _ in _aces(git, sid)):
        _restrict(git, sid, "(RX,W)", "(OI)(CI)(IO)(M)")
    os.makedirs(hooks, exist_ok=True)
    if os.path.isfile(config) and _aces(config, sid) != _READ_ONLY:
        _restrict(config, sid, "(RX)")
    if any("ID" in f for f, _ in _aces(hooks, sid)):
        _restrict(hooks, sid, "(OI)(CI)(RX)")
        # Files already inside keep inheriting, now read-only.


# ---------------------------------------------------------------------------
# Toolchains
# ---------------------------------------------------------------------------

_prepared: list[str] | None = None


def _tool_roots() -> list[str]:
    from config import SANDBOX_TOOL_DIRS
    roots = [sys.base_prefix, sys.prefix]
    node = shutil.which("node")
    if node:
        roots.append(os.path.dirname(os.path.realpath(node)))
    if shutil.which("go"):
        try:
            r = subprocess.run(["go", "env", "GOROOT"], capture_output=True, text=True, timeout=20)
            roots.append(r.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
    roots += SANDBOX_TOOL_DIRS
    return list(dict.fromkeys(os.path.realpath(r) for r in roots if r and os.path.isdir(r)))


_NODE_PIPE = rb"\\?\pipe\uv\%llu-%lu"
_NODE_LOCAL_PIPE = rb"\\.\pipe\LOCAL\%x-%x"  # must stay the same length


def _patch_node(exe: str) -> None:
    """Let a *copy* of node.exe start child processes inside a container.

    Node talks to children over named pipes, and containers may only create those
    under ``\\\\.\\pipe\\LOCAL``; stock Node retries its own name forever. The
    name is one fixed string in the program, so swap it for an allowed one.
    """
    with open(exe, "rb") as f:
        data = f.read()
    if data.count(_NODE_PIPE) != 1:
        logger.warning("Sandbox: unknown Node build; npm scripts and test runners that "
                       "start child processes may hang in the sandbox")
        return
    with open(exe, "wb") as f:
        f.write(data.replace(_NODE_PIPE, _NODE_LOCAL_PIPE))


def _copy_tools(root: str) -> str:
    from config import SANDBOX_TOOLS_CACHE
    copy = os.path.join(SANDBOX_TOOLS_CACHE, uuid.uuid5(uuid.NAMESPACE_URL, root).hex[:12])
    shutil.rmtree(copy, ignore_errors=True)
    shutil.copytree(root, copy)
    node = os.path.join(copy, "node.exe")
    if os.path.isfile(node):
        _patch_node(node)
    return copy


def prepare_tools() -> list[str]:
    """Make toolchains readable in containers; return PATH entries to prepend.

    Slow the first time (a minute or so), then only checks a marker file.
    """
    global _prepared
    with _lock:
        if _prepared is not None:
            return _prepared
        from config import SANDBOX_TOOLS_CACHE
        os.makedirs(SANDBOX_TOOLS_CACHE, exist_ok=True)
        sid = _tools_sid()
        _grant(RUNTIME_DIR, sid, "(RX)")
        _grant(SANDBOX_TOOLS_CACHE, sid, "(RX)")
        marker = os.path.join(SANDBOX_TOOLS_CACHE, "ready.json")
        try:
            with open(marker, encoding="utf-8") as f:
                ready = json.load(f)
        except (OSError, ValueError):
            ready = {}
        paths = []
        for root in _tool_roots():
            node = os.path.join(root, "node.exe")
            is_node = os.path.isfile(node)
            stamp = os.stat(node if is_node else root).st_mtime
            use = root
            if is_node or not _aces(root, "AC"):  # "AC": every container can read it already
                done = ready.get(root)
                if done and done[0] == stamp and os.path.isdir(done[1]):
                    use = done[1]
                else:
                    logger.info("Sandbox: preparing %s (first time only, can take a minute)", root)
                    if is_node:
                        use = _copy_tools(root)
                    else:
                        try:
                            _icacls(root, "/grant", f"*{sid}:(OI)(CI)(RX)")
                        except SandboxError:
                            use = _copy_tools(root)
                    ready[root] = [stamp, use]
                    with open(marker, "w", encoding="utf-8") as f:
                        json.dump(ready, f)
            paths += [p for p in (use, os.path.join(use, "bin"), os.path.join(use, "Scripts"))
                      if os.path.isdir(p)]
        _prepared = paths
        return paths


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------

def _git_setting(env: dict, key: str, value: str) -> None:
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    env.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": key,
                f"GIT_CONFIG_VALUE_{n}": value})


def container_env(env: dict, state: str) -> dict:
    """Point home, temp and caches at the state dir, the only place they work."""
    env = {k.upper() if k.upper() == "PATH" else k: v for k, v in env.items()}
    dirs = {k: os.path.join(state, *v.split("/")) for k, v in {
        "TEMP": "tmp", "TMP": "tmp", "TMPDIR": "tmp", "USERPROFILE": "home", "HOME": "home",
        "APPDATA": "home/AppData/Roaming", "LOCALAPPDATA": "home/AppData/Local",
        "GOPATH": "gopath", "GOCACHE": "gocache", "GH_CONFIG_DIR": "gh",
    }.items()}
    for d in dirs.values():
        os.makedirs(d, exist_ok=True)
    env.update(dirs)
    # Windows replaces TEMP with this folder when it starts a container, but
    # never creates it because LOCALAPPDATA is ours.
    os.makedirs(os.path.join(dirs["LOCALAPPDATA"], "Packages", _name(state), "AC", "Temp"),
                exist_ok=True)
    env["GOTOOLCHAIN"] = "local"
    user_scripts = os.path.join(
        state, "pyuser", f"Python{sys.version_info[0]}{sys.version_info[1]}", "Scripts")
    env["PATH"] = os.pathsep.join(
        [user_scripts, os.path.join(state, "npm-global"), *prepare_tools(), env.get("PATH", "")])
    env["PYTHONPATH"] = os.pathsep.join(p for p in (RUNTIME_DIR, env.get("PYTHONPATH")) if p)
    shim = os.path.join(RUNTIME_DIR, "node_shim.cjs").replace(os.sep, "/")
    env["NODE_OPTIONS"] = f'{env.get("NODE_OPTIONS", "")} --require "{shim}"'.strip()
    env["NODE_PRESERVE_SYMLINKS"] = env["NODE_PRESERVE_SYMLINKS_MAIN"] = "1"
    # Certificates are still verified; only the online revocation lookup, which
    # Windows does outside the proxy and so can't work here, is skipped.
    _git_setting(env, "http.sslBackend", "schannel")
    _git_setting(env, "http.schannelCheckRevoke", "false")
    git_config = env.get("GIT_CONFIG_GLOBAL")
    if git_config and os.path.isfile(git_config) and not _aces(git_config, _tools_sid()):
        _icacls(git_config, "/grant", f"*{_tools_sid()}:(R)")
    return env


_FILE_COMMAND = re.compile(r"(^|[&|(]\s*)(dir|del|erase)(?=[\s/]|$)", re.IGNORECASE)
_BARE_EXE_PATH = re.compile(r"(^|[&|(]\s*)([A-Za-z]:[\\/][^\s\"&|<>^]+\.exe)(?=\s|$)", re.IGNORECASE)


def shell_command(command: str) -> str:
    """cmd.exe command line, avoiding the parts of cmd that need the drive root."""
    python = getattr(sys, "_base_executable", None) or sys.executable
    tool = os.path.join(RUNTIME_DIR, "filecmd.py")
    command = _BARE_EXE_PATH.sub(lambda m: f'{m[1]}"{m[2]}"', command)
    command = _FILE_COMMAND.sub(
        lambda m: f'{m[1]}"{python}" "{tool}" {"dir" if m[2].lower() == "dir" else "del"} ', command)
    return f'cmd.exe /d /s /c "{command}"'


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------

class _Process:
    """One command in a container, and every process it starts (a job)."""

    def __init__(self, cmdline: str, cwd: str, env: dict, sid: int, network: bool,
                 stdout, stderr):
        caps = [_capability_sid(_TOOLS_CAPABILITY)]
        if network:
            caps += [_capability_sid(c) for c in _NETWORK_CAPABILITIES]
        cap_array = (_SidAttr * len(caps))(*[_SidAttr(c, 4) for c in caps])  # 4 = enabled
        security = _SecurityCapabilities(sid, cap_array, len(caps), 0)

        self.job = _CreateJobObject(None, None)
        _check(self.job)
        limits = _JobLimits(LimitFlags=0x2000)  # closing the job kills what's in it
        _check(_SetJobInfo(self.job, 9, C.byref(limits), C.sizeof(limits)))

        with open(os.devnull, "rb") as nul:
            handles = [msvcrt.get_osfhandle(f.fileno()) for f in (nul, stdout, stderr)]
            for h in handles:
                os.set_handle_inheritable(h, True)
            unique = list(dict.fromkeys(handles))
            handle_array = (W.HANDLE * len(unique))(*unique)
            size = C.c_size_t()
            _InitAttrs(None, 2, 0, C.byref(size))
            attrs = C.create_string_buffer(size.value)
            _check(_InitAttrs(attrs, 2, 0, C.byref(size)))
            try:
                _check(_UpdateAttr(attrs, 0, 0x20009, C.byref(security), C.sizeof(security), None, None))
                # Only these three handles are inherited, not everything open here.
                _check(_UpdateAttr(attrs, 0, 0x20002, handle_array, C.sizeof(handle_array), None, None))
                si = _StartupInfoEx(cb=C.sizeof(_StartupInfoEx), dwFlags=0x100,
                                    hStdInput=handles[0], hStdOutput=handles[1],
                                    hStdError=handles[2], lpAttributeList=C.cast(attrs, P))
                block = "".join(f"{k}={v}\0" for k, v in
                                sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0"
                pi = _ProcessInfo()
                # EXTENDED_STARTUPINFO | UNICODE_ENV | NO_WINDOW | SUSPENDED
                _check(_CreateProcess(None, C.create_unicode_buffer(cmdline), None, None, True,
                                      0x80000 | 0x400 | 0x8000000 | 0x4,
                                      C.create_unicode_buffer(block), cwd,
                                      C.byref(si), C.byref(pi)))
            except BaseException:
                _Close(self.job)
                raise
            finally:
                _DeleteAttrs(attrs)
        self.handle = pi.hProcess
        if not _AssignJob(self.job, self.handle):
            err = C.WinError(C.get_last_error())
            _TerminateProcess(self.handle, 1)
            _Close(pi.hThread)
            self.close()
            raise err
        _ResumeThread(pi.hThread)
        _Close(pi.hThread)

    def wait(self, timeout: float | None) -> int | None:
        """Exit code, or None if still running after *timeout* seconds."""
        if _Wait(self.handle, 0xFFFFFFFF if timeout is None else int(timeout * 1000)) != 0:
            return None
        code = W.DWORD()
        _GetExitCode(self.handle, C.byref(code))
        return code.value

    def kill(self) -> None:
        _TerminateJob(self.job, 1)
        _Wait(self.handle, 5000)

    def active(self) -> bool:
        """True while any process the command started is still running."""
        info = (W.DWORD * 12)()  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        return bool(_QueryJob(self.job, 1, info, C.sizeof(info), None)) and info[10] > 0

    def close(self) -> None:
        _Close(self.handle)
        _Close(self.job)


# ---------------------------------------------------------------------------
# Allowlisted network: relay in the container, pipe, egress proxy
# ---------------------------------------------------------------------------

def _user_sid() -> str:
    r = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True)
    return r.stdout.strip().rsplit(",", 1)[-1].strip('"')


class _Relay:
    def __init__(self, sid: int, env: dict, proxy_port: int):
        self.name = rf"\\.\pipe\sdlc-sandbox-{uuid.uuid4().hex}"
        self.proxy_port = proxy_port
        sd = P()
        # This user, and this one container; the label lets low-trust processes in.
        _check(_SddlToSd(f"D:P(A;;GA;;;{_user_sid()})(A;;GRGW;;;{_sid_str(sid)})S:(ML;;NW;;;LW)",
                         1, C.byref(sd), None))
        self._sa = _SecurityAttributes(C.sizeof(_SecurityAttributes), sd, False)
        first = self._new_pipe()
        threading.Thread(target=self._accept, args=(first,), daemon=True,
                         name="sandbox-relay").start()
        python = getattr(sys, "_base_executable", None) or sys.executable
        r, w = os.pipe()
        with os.fdopen(r, "rb") as out, os.fdopen(w, "wb") as child_out, \
                open(os.devnull, "wb") as nul:
            self.proc = _Process(
                subprocess.list2cmdline([python, "-I", os.path.join(RUNTIME_DIR, "relay.py"), self.name]),
                RUNTIME_DIR, env, sid, False, child_out, nul)
            child_out.close()
            line = out.readline()
        if not line.strip().isdigit():
            self.proc.kill()
            raise SandboxError("the sandbox network relay did not start")
        self.port = int(line)

    def _new_pipe(self) -> int:
        return _winapi.CreateNamedPipe(
            self.name, _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_OVERLAPPED,
            _winapi.PIPE_TYPE_MESSAGE | _winapi.PIPE_READMODE_MESSAGE | _winapi.PIPE_WAIT,
            _winapi.PIPE_UNLIMITED_INSTANCES, 65536, 65536, 0, C.addressof(self._sa))

    def _accept(self, handle: int) -> None:
        while True:
            try:
                ov = _winapi.ConnectNamedPipe(handle, overlapped=True)
                ov.GetOverlappedResult(True)
            except OSError as e:
                if e.winerror != _winapi.ERROR_PIPE_CONNECTED:
                    logger.warning("sandbox relay pipe failed: %s", e)
                    _winapi.CloseHandle(handle)
                    handle = self._new_pipe()
                    continue
            conn, handle = PipeConnection(handle), self._new_pipe()
            threading.Thread(target=self._forward, args=(conn,), daemon=True).start()

    def _forward(self, conn: PipeConnection) -> None:
        try:
            sock = socket.create_connection(("127.0.0.1", self.proxy_port), timeout=10)
        except OSError:
            conn.close()
            return
        sock.settimeout(None)
        pump(sock, conn)


_relays: dict[str, _Relay] = {}
# Commands that left a server running for the next command. Held until the
# workspace is wiped or this program exits; letting go of one kills it.
_background: dict[str, list[_Process]] = {}


def _finish(name: str, proc: _Process) -> None:
    with _lock:
        keep = []
        for p in _background.pop(name, []) + [proc]:
            if p.active():
                keep.append(p)
            else:
                p.close()
        if keep:
            _background[name] = keep


def _relay_port(name: str, sid: int, env: dict, proxy_port: int) -> int:
    with _lock:
        relay = _relays.get(name)
        if relay is None or relay.proxy_port != proxy_port or relay.proc.wait(0) is not None:
            if relay:
                relay.proc.kill()
            relay = _relays[name] = _Relay(sid, env, proxy_port)
        return relay.port


# ---------------------------------------------------------------------------
# Entry points used by utils/sandbox
# ---------------------------------------------------------------------------

def _name(state: str) -> str:
    return "sdlc." + os.path.basename(state)


def probe() -> tuple[bool, str]:
    """Check that a container really starts and really is confined."""
    from config import SANDBOX_TOOLS_CACHE
    try:
        prepare_tools()
        with tempfile.TemporaryDirectory(prefix="sbx-probe-") as d:
            secret = os.path.join(d, "secret")
            with open(secret, "w") as f:
                f.write("x")
            with tempfile.TemporaryFile() as out:
                proc = _Process(f'cmd /d /c type "{secret}"', SANDBOX_TOOLS_CACHE,
                                dict(os.environ), _container_sid("sdlc.probe"), False, out, out)
                try:
                    code = proc.wait(30)
                    if code is None:
                        proc.kill()
                finally:
                    proc.close()
        if code == 0:
            return False, "AppContainer did not block access to a private file"
        return (True, "") if code == 1 else (False, f"AppContainer probe failed ({code})")
    except Exception as e:  # noqa: BLE001
        return False, f"AppContainer unavailable: {e}"


def run(cmdline: str, cwd: str, workspace: str, state: str, env: dict,
        network: str, proxy_port: int | None, add_proxy, timeout: float | None
        ) -> tuple[int | None, bytes, bytes]:
    """Run *cmdline* confined; returns (exit code or None on timeout, out, err).

    *add_proxy(env, port)* returns env with the proxy variables set.
    """
    from config import REPO_CACHE_DIR, SANDBOX_ALLOW_WRITE_EXTRA
    name = _name(state)
    sid = _container_sid(name)
    sid_text = _sid_str(sid)
    _check_workspace(workspace)
    with _lock:
        _grant(workspace, sid_text, "(M)")
        _grant(state, sid_text, "(M)")
        for extra in SANDBOX_ALLOW_WRITE_EXTRA:
            if os.path.isdir(extra):
                _grant(os.path.realpath(extra), sid_text, "(M)")
        if os.path.isdir(REPO_CACHE_DIR):
            _grant(os.path.realpath(REPO_CACHE_DIR), _tools_sid(), "(RX)")
        _protect_git(workspace, sid_text)
    env = container_env(env, state)
    if proxy_port:
        env = add_proxy(env, _relay_port(name, sid, env, proxy_port))
    # Files, not pipes: a server left running in the background keeps its output
    # handle open, and waiting for a pipe to close would hang until the timeout.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = _Process(cmdline, cwd, env, sid, network == "open", out, err)
        try:
            code = proc.wait(timeout)
            if code is None:
                proc.kill()
        finally:
            _finish(name, proc)
        out.seek(0)
        err.seek(0)
        return code, out.read(), err.read()


def forget(state: str) -> None:
    """Stop everything still running for the workspace; unregister its container."""
    name = _name(state)
    with _lock:
        for proc in _background.pop(name, []):
            proc.close()
        relay = _relays.pop(name, None)
        if relay:
            relay.proc.kill()
            relay.proc.close()
        if _sids.pop(name, None):
            _DeleteProfile(name)
