"""Loaded by every Python started inside the Windows sandbox (via PYTHONPATH).

Works around three things a sandboxed process can't do the usual way:

- ``mkdir(mode=0o700)`` means "only the user account may enter" since 3.13. A
  sandboxed process is the user *minus* most rights, so it locks itself out of
  the folder it just made, breaking tempfile and pytest. Use the normal
  inherited permissions; other tasks still can't read the folder.
- Named pipes may only be created under ``\\\\.\\pipe\\LOCAL\\``. multiprocessing
  and asyncio subprocesses pick names outside it.
- venv and pip start Python with a fresh PYTHONPATH, which would drop this file.
"""
import os
import sys

if sys.platform == "win32":
    import _winapi

    _here = os.path.dirname(os.path.abspath(__file__))
    _mkdir = os.mkdir

    def mkdir(path, mode=0o777, *, dir_fd=None):
        return _mkdir(path, 0o777 if mode == 0o700 else mode, dir_fd=dir_fd)

    os.mkdir = mkdir

    def _local_pipe(fn):
        prefixes = tuple("\\\\.\\pipe\\" + p for p in ("pyc-", "python-pipe-"))

        def call(name, *args):
            if isinstance(name, str) and name.startswith(prefixes):
                name = "\\\\.\\pipe\\LOCAL\\" + name[9:]
            return fn(name, *args)
        return call

    for _name in ("CreateNamedPipe", "CreateFile", "WaitNamedPipe"):
        setattr(_winapi, _name, _local_pipe(getattr(_winapi, _name)))

    _create_process = _winapi.CreateProcess

    def _with_shim(*args):
        args = list(args)
        if isinstance(args[6], dict):
            env = dict(args[6])
            paths = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p and p != _here]
            env["PYTHONPATH"] = os.pathsep.join([_here, *paths])
            args[6] = env
        return _create_process(*args)

    _winapi.CreateProcess = _with_shim

    # Only the first sitecustomize on the path is imported; run the one we hid.
    for _p in sys.path:
        _f = os.path.join(_p or ".", "sitecustomize.py")
        if _p and os.path.abspath(_p) != _here and os.path.isfile(_f):
            with open(_f, "rb") as _src:
                exec(compile(_src.read(), _f, "exec"), {"__name__": "sitecustomize", "__file__": _f})
            break
