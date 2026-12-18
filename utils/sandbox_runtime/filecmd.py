"""``dir`` and ``del`` for the Windows sandbox.

cmd.exe's own versions inspect the drive root first, which a container may not
open, so they fail even inside the workspace. utils/sandbox swaps these in.
"""
import fnmatch
import glob
import os
import stat
import sys
import time


def matches(pattern, recurse):
    """Paths for one argument: a folder, a file or a wildcard, optionally below it."""
    if not recurse:
        return sorted(glob.glob(pattern, include_hidden=True)) if glob.has_magic(pattern) else [pattern]
    folder, name = (pattern, "*") if os.path.isdir(pattern) else os.path.split(pattern)
    return [os.path.join(d, n) for d, dirs, files in os.walk(folder or ".")
            for n in sorted(dirs + files) if fnmatch.fnmatch(n, name)]


def cmd_dir(args, flags):
    bare, recurse, code = "/b" in flags, "/s" in flags, 0
    only_dirs, only_files = "/ad" in flags, "/a-d" in flags
    for arg in args or ["."]:
        is_folder = os.path.isdir(arg)
        paths = matches(arg, recurse)
        if is_folder and not recurse:
            paths = [os.path.join(arg, n) for n in sorted(os.listdir(arg))]
        paths = [p for p in paths if os.path.lexists(p)
                 and not (only_dirs and not os.path.isdir(p))
                 and not (only_files and os.path.isdir(p))]
        if not paths and not is_folder:
            print("File Not Found", file=sys.stderr)
            code = 1
        for p in paths:
            shown = os.path.abspath(p) if recurse else os.path.basename(p)
            if bare:
                print(shown)
            else:
                st = os.lstat(p)
                when = time.strftime("%Y-%m-%d  %H:%M", time.localtime(st.st_mtime))
                size = "<DIR>" if os.path.isdir(p) else f"{st.st_size:,}"
                print(f"{when}  {size:>15} {shown}")
    return code


def cmd_del(args, flags):
    if not args:
        print("The syntax of the command is incorrect.", file=sys.stderr)
        return 1
    code = 0
    for arg in args:
        pattern = os.path.join(arg, "*") if os.path.isdir(arg) else arg
        for p in matches(pattern, "/s" in flags):
            if os.path.isdir(p):
                continue  # like del: files only
            try:
                if "/f" in flags:
                    os.chmod(p, stat.S_IWRITE)
                os.remove(p)
            except FileNotFoundError:
                print(f"Could Not Find {os.path.abspath(p)}", file=sys.stderr)
            except OSError as e:
                print(f"{p}: {e.strerror}", file=sys.stderr)
                code = 1
    return code


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    rest = sys.argv[2:]
    switches = {a.lower().replace(":", "") for a in rest if a.startswith("/")}
    names = [a for a in rest if not a.startswith("/")]
    sys.exit((cmd_dir if sys.argv[1] == "dir" else cmd_del)(names, switches))
