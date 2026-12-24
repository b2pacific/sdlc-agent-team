"""Runs the linters, formatters and type checkers a repository uses itself.

Only tools the repository configures (gofmt and cargo fmt always apply), only for files the
task changed, and only problems the task added: every check that complains runs again on
the code as it was before the task, and what it said there already is left out.

Checks run on throwaway copies of the workspace, because many `lint` scripts rewrite files.
The one thing changed in the workspace is formatting, of files that were well formatted
before. Everything else is for the coding agent (see ``agents/coding/agent.py``).
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field

from utils import original_code, sandbox

logger = logging.getLogger(__name__)

META_KEY = "repo_checks"
_MAX_SHOWN = 6_000
_IGNORED_DIRS = {"node_modules", "vendor", ".venv", "venv", "third_party", "dist", "build"}
_JS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte", ".astro")


@dataclass
class Check:
    name: str
    command: str
    folder: str = ""                    # inside the workspace
    files: list[str] = field(default_factory=list)      # relative to folder
    problem_codes: tuple[int, ...] = ()  # exit codes that mean "found problems"; () = any
    fix: str = ""                       # changes the files named after it
    fix_all: str = ""                   # changes the whole project: only if it was clean
    fix_new_files_only: bool = False


@dataclass
class Report:
    ran: list[str] = field(default_factory=list)
    problems: dict[str, str] = field(default_factory=dict)      # check -> what is new
    skipped: list[str] = field(default_factory=list)

    def describe(self) -> str:
        return "\n\n".join(f"{name}:\n{text}" for name, text in self.problems.items())

    def summary(self) -> str:
        """One line for a pull request or a log."""
        clean = [n for n in self.ran if n not in self.problems]
        parts = []
        if clean:
            parts.append(f"no new problems from {', '.join(clean)}")
        if self.problems:
            parts.append(f"**new problems left** from {', '.join(self.problems)}")
        if self.skipped:
            parts.append(f"not run: {'; '.join(self.skipped)}")
        return "; ".join(parts)


def _quote(path: str) -> str:
    return f'"{path}"' if os.name == "nt" else shlex.quote(path)


def _read(*path: str) -> str:
    try:
        with open(os.path.join(*path), encoding="utf-8", errors="replace") as f:
            return f.read(400_000)
    except OSError:
        return ""


def _ancestors(folder: str):
    """*folder* and its parents, up to "" (the workspace)."""
    while True:
        yield folder
        if not folder:
            return
        folder = os.path.dirname(folder)


def _group(files: list[str], has) -> dict[str, list[str]]:
    """Files by the nearest folder above them for which has(folder) is true."""
    groups: dict[str, list[str]] = {}
    for path in files:
        home = next((d for d in _ancestors(os.path.dirname(path)) if has(d)), None)
        if home is not None:
            groups.setdefault(home, []).append(os.path.relpath(path, home or ".").replace(os.sep, "/"))
    return groups


class _Finder:
    def __init__(self, workspace: str, changed: list[str]):
        self.ws = workspace
        self.files = [f for f in changed if os.path.isfile(os.path.join(workspace, f))
                      and not _IGNORED_DIRS.intersection(f.split("/"))]
        self.checks: list[Check] = []
        self.skipped: list[str] = []
        # Where projects say which tools they run.
        self.usage = "\n".join(
            _read(p) for name in (".github/workflows/*.y*ml", ".pre-commit-config.yaml", "Makefile",
                                  "justfile", "Justfile", "tox.ini", "noxfile.py", ".gitlab-ci.yml")
            for p in sorted(glob.glob(os.path.join(glob.escape(workspace), name)))
            if os.path.isfile(p))

    def find(self) -> None:
        self._go()
        self._rust()
        self._python()
        self._javascript()
        if (not self.checks and not self.skipped and re.search(r"(?m)^lint\s*:(?!=)", _read(self.ws, "Makefile"))
                and any(not f.endswith((".md", ".txt", ".rst")) for f in self.files) and shutil.which("make")):
            self.checks.append(Check("make lint", "make lint"))

    def _of(self, *endings: str) -> list[str]:
        return [f for f in self.files if f.endswith(endings)]

    def _has(self, *names: str):
        return lambda folder: any(os.path.isfile(os.path.join(self.ws, folder, n)) for n in names)

    def _tool(self, name: str) -> bool:
        if shutil.which(name):
            return True
        note = f"{name} is not installed"
        if note not in self.skipped:
            self.skipped.append(note)
        return False

    def _go(self) -> None:
        config = self._has(".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json")
        for folder, files in _group(self._of(".go"), self._has("go.mod")).items():
            names = " ".join(map(_quote, files))
            if self._tool("gofmt"):
                self.checks.append(Check("gofmt", f"gofmt -l {names}", folder, files, fix="gofmt -w"))
            if any(map(config, _ancestors(folder))) and self._tool("golangci-lint"):
                packages = sorted({"./" + os.path.dirname(f) for f in files})
                # Without the limits it hides repeated problems, new ones too.
                self.checks.append(Check(
                    "golangci-lint", "golangci-lint run --allow-parallel-runners "
                    "--max-issues-per-linter=0 --max-same-issues=0 " + " ".join(map(_quote, packages)),
                    folder, files, (1,)))

    def _rust(self) -> None:
        for folder, files in _group(self._of(".rs"), self._has("Cargo.toml")).items():
            if not self._tool("cargo"):
                return
            self.checks.append(Check("cargo fmt", "cargo fmt --check", folder, files, (1,),
                                     fix_all="cargo fmt"))
            if "clippy" in self.usage:
                self.checks.append(Check(
                    "clippy", "cargo clippy --quiet --all-targets -- -D warnings", folder, files))

    def _python(self) -> None:
        files = self._of(".py", ".pyi")
        if not files:
            return

        def configured(section: str, *names: str, usage: str = ""):
            """Folders that configure a tool; the root when CI or pre-commit runs it."""
            in_file = re.compile(rf"(?m)^\[(?:tool[.:])?{section}(?:[.\]:])")

            def has(folder):
                return (self._has(*names)(folder)
                        or any(in_file.search(_read(self.ws, folder, f))
                               for f in ("pyproject.toml", "setup.cfg", "tox.ini"))
                        or bool(not folder and usage and re.search(usage, self.usage)))
            return has

        def add(tool: str, name: str, args: str, group: dict, codes=(1,), **kw):
            for folder, own in group.items():
                python = self._python_with(tool)
                if python:
                    self.checks.append(Check(
                        name, f"{python} -m {tool} {args} " + " ".join(map(_quote, own)),
                        folder, own, codes,
                        **{k: f"{python} -m {tool} {v}" if isinstance(v, str) else v
                           for k, v in kw.items()}))

        ruff = _group(files, configured("ruff", "ruff.toml", ".ruff.toml", usage=r"ruff check|ruff-pre-commit"))
        if re.search(r"ruff format|id: ruff-format", self.usage) or any(
                "[tool.ruff.format]" in _read(self.ws, d, "pyproject.toml") for d in ruff):
            add("ruff", "ruff format", "format --check --no-cache --force-exclude", ruff,
                fix="format --no-cache --force-exclude")
        add("ruff", "ruff check", "check --no-cache --output-format=concise --force-exclude", ruff,
            fix="check --fix --no-cache --quiet --force-exclude", fix_new_files_only=True)
        add("black", "black", "--check", _group(files, configured(
            "black", usage=r"psf/black|\bblack (--check|\.)")), fix="--quiet")
        add("flake8", "flake8", "", _group(files, configured(
            "flake8", ".flake8", usage=r"pycqa/flake8")))
        add("mypy", "mypy", f"--cache-dir={os.devnull} --no-error-summary", _group(files, configured(
            "mypy", "mypy.ini", ".mypy.ini", usage=r"mirrors-mypy|\bmypy [\w.-]")))

    def _python_with(self, tool: str) -> str:
        """A Python that has *tool*; installs it into the task's own folder if needed."""
        from utils.safe_env import scrubbed_env
        names = [".venv/bin/python", "venv/bin/python"]
        pythons = [os.path.join(self.ws, n) for n in names if os.path.exists(os.path.join(self.ws, n))]
        system = "python" if os.name == "nt" else "python3"
        env = {**scrubbed_env(), "PIP_BREAK_SYSTEM_PACKAGES": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}

        def works(python):
            return self._ok(f"{_quote(python)} -m {tool} --version", env)
        for python in [*pythons, system]:
            if works(python):
                return _quote(python)
        version = self._pinned(tool)
        if self._ok(f"{system} -m pip install --quiet --user {tool}{'==' + version if version else ''}",
                    env) and works(system):
            return system
        note = f"{tool} could not be installed"
        if note not in self.skipped:
            self.skipped.append(note)
        return ""

    def _ok(self, command: str, env: dict) -> bool:
        try:
            return sandbox.run(command, cwd=self.ws, timeout=120, env=env).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _pinned(self, tool: str) -> str:
        """The version the repository uses: another one may report other problems."""
        for name in ("uv.lock", "poetry.lock"):
            m = re.search(rf'name = "{tool}"\s+version = "([\w.]+)"', _read(self.ws, name))
            if m:
                return m[1]
        texts = [_read(p) for p in sorted(glob.glob(os.path.join(glob.escape(self.ws), "*requirements*.txt")))]
        for text in [*texts, _read(self.ws, "pyproject.toml"), _read(self.ws, "setup.cfg"), self.usage]:
            m = re.search(rf"(?<![\w-]){tool}\s*==\s*([\d.]+\d)", text)
            if m:
                return m[1]
        hook = {"ruff": "ruff-pre-commit", "mypy": "mirrors-mypy"}.get(tool, f"/{tool}")
        m = re.search(rf"repo:\s*\S*{hook}(?:\.git)?\s+rev:\s*[\"']?v?([\d.]+\d)",
                      _read(self.ws, ".pre-commit-config.yaml"))
        return m[1] if m else ""

    def _javascript(self) -> None:
        def scripts(folder: str) -> dict:
            try:
                found = json.loads(_read(self.ws, folder, "package.json") or "{}").get("scripts")
            except (ValueError, AttributeError):
                return {}
            return {k: v for k, v in found.items() if isinstance(v, str)} if isinstance(found, dict) else {}

        def wanted(folder: str) -> list[tuple[str, str]]:
            own, names = scripts(folder), []
            for options in (("format:check", "check:format", "fmt:check", "prettier:check"),
                            ("lint:ci", "lint"),
                            ("typecheck", "type-check", "check-types", "check:types")):
                names += [o for o in options if o in own][:1]
            if re.search(r"svelte-check|astro check|tsc|biome", own.get("check", "")):
                names.append("check")
            seen, result = set(), []        # some projects have one script under two names
            for name in names:
                if own[name] not in seen:
                    seen.add(own[name])
                    fixer = next((n for n in ("format", "fmt") if n in own), "")
                    result.append((name, fixer if re.search("format|fmt|prettier", name) else ""))
            return result

        for folder, files in _group(self._of(*_JS), lambda d: bool(wanted(d))).items():
            if not self._tool("npm"):
                return
            where = f" in {folder}" if folder else ""
            if not any(os.path.isdir(os.path.join(self.ws, d, "node_modules")) for d in _ancestors(folder)):
                self.skipped.append(f"{', '.join(n for n, _ in wanted(folder))}{where}: "
                                    "its packages are not installed")
                continue
            for name, fixer in wanted(folder):
                self.checks.append(Check(f"npm run {name}{where}", f"npm run --silent {name}", folder, files,
                                         fix_all=f"npm run --silent {fixer}" if fixer else ""))


_BROKEN = re.compile(r"command not found|: not found|No module named|Cannot find (?:module|package)|"
                     r"unsupported version of the configuration|can't load config|is not recognized as", re.I)
_TOTAL = re.compile(r"^\W*(?:found |checked )?N (?:\w+ )?(?:error|problem|issue|file|warning)\b", re.I)
_PLURAL = re.compile(r"\b(error|problem|file|warning|issue|line)s\b")


def _key(line: str) -> str:
    """*line* without what changes when code moves: numbers, spacing, colours."""
    line = re.sub(r"\x1b\[[0-9;]*m", "", line)
    return _PLURAL.sub(r"\1", re.sub(r"\s+", " ", re.sub(r"\d+", "N", line)).strip())


def _new_lines(now: str, before: str) -> str:
    """Lines of *now* that *before* didn't have, each with the heading it is under."""
    known = Counter(map(_key, before.splitlines()))
    shown, heading, heading_shown = [], "", True
    for line in now.splitlines():
        key = _key(line)
        if not key:
            continue
        if not line[0].isspace():
            heading, heading_shown = line, False
        if known[key] > 0:
            known[key] -= 1
            continue
        if _TOTAL.search(key) or not re.search(r"\w", key):
            continue
        if line[0].isspace() and heading and not heading_shown:
            shown.append(heading)
        heading_shown = True
        shown.append(line)
    return "\n".join(shown)


class _Session:
    """Runs checks for one workspace, and remembers what they said about the old code."""

    def __init__(self, workspace: str, commit: str):
        self.ws, self.commit = os.path.realpath(workspace), commit
        self.has_old = original_code.available(self.ws, commit)
        self._old: dict[tuple[str, str], tuple[int | None, str]] = {}

    def _execute(self, check: Check, copy: str, env: dict) -> tuple[int | None, str]:
        from config import REPO_CHECK_TIMEOUT_SEC
        folder = os.path.join(copy, check.folder)
        if not os.path.isdir(folder):
            return 0, ""                # a new part of the project
        command = check.command.replace(self.ws, copy)
        try:
            r = sandbox.run(command, cwd=folder, workspace=self.ws, timeout=REPO_CHECK_TIMEOUT_SEC,
                            env={**env, "CI": "true", "NO_COLOR": "1"})
        except subprocess.TimeoutExpired:
            return None, ""
        text = "\n".join(p.rstrip() for p in (r.stdout, r.stderr) if p.strip())
        return r.returncode, text.replace(copy + os.sep, "").replace(copy, ".")

    def run(self, checks: list[Check], report: Report) -> list[tuple[Check, bool]]:
        """Adds to *report*; returns the checks with new problems, and whether the old
        code was clean."""
        from utils.stage_context import is_cancelled
        failed = []
        with ExitStack() as stack:
            now = old = None
            for check in checks:
                if is_cancelled():
                    break
                now = now or stack.enter_context(original_code.copy_of(self.ws))
                code, text = self._execute(check, *now)
                found = code == 0 and check.name == "gofmt" and bool(text)      # always exits with 0
                if code == 0 and not found:
                    self._ran(report, check)
                    continue
                before: tuple[int | None, str] = (0, "")
                key = (check.name, check.command)
                if self.has_old and code is not None:
                    if key not in self._old:
                        old = old or stack.enter_context(original_code.copy_of(self.ws, self.commit))
                        self._old[key] = self._execute(check, *old)
                    before = self._old[key]
                was_clean = before[0] == 0 and not (check.name == "gofmt" and before[1])
                broken = not found and (code in (None, 126, 127) or bool(_BROKEN.search(text)) or bool(
                    check.problem_codes and code not in check.problem_codes))
                if code is None or before[0] is None or (broken and not (self.has_old and was_clean)):
                    last = text.splitlines()[-1][:200] if text else ""
                    why = "took too long" if None in (code, before[0]) else f"could not run ({last})"
                    report.skipped.append(f"{check.name} {why}")
                    continue
                self._ran(report, check)
                new = _new_lines(text, before[1]) or (text or f"exit code {code}" if was_clean else "")
                if new:
                    old_text = report.problems.get(check.name)
                    new = f"{old_text}\n{new}" if old_text else new
                    report.problems[check.name] = new[:_MAX_SHOWN] + ("\n[cut]" if len(new) > _MAX_SHOWN else "")
                    failed.append((check, was_clean))
        return failed

    @staticmethod
    def _ran(report: Report, check: Check) -> None:
        if check.name not in report.ran:
            report.ran.append(check.name)

    def fix(self, check: Check, was_clean: bool, problems: str) -> bool:
        """Let the tool itself repair the workspace, where that touches only the task's files."""
        from config import REPO_CHECK_TIMEOUT_SEC
        from utils.safe_env import scrubbed_env
        command = check.fix_all if was_clean else ""
        if check.fix:
            named = [f for f in check.files
                     if re.search(rf"(?<![\w/-]){re.escape(os.path.join(check.folder, f))}(?![\w-])|"
                                  rf"(?<![\w/-]){re.escape(f)}(?![\w-])", problems.replace("./", ""))]
            if check.fix_new_files_only and self.has_old:
                named = [f for f in named if not self._existed(os.path.join(check.folder, f))]
            command = f"{check.fix} {' '.join(map(_quote, named))}" if named else ""
        if not command:
            return False
        try:
            sandbox.run(command, cwd=os.path.join(self.ws, check.folder), timeout=REPO_CHECK_TIMEOUT_SEC,
                        env=scrubbed_env())
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.warning(f"{check.name}: could not fix the formatting: {e}")
        return True

    def _existed(self, path: str) -> bool:
        from agents.coding.git_manager import _run
        return _run(["git", "cat-file", "-e", f"{self.commit}:{path}"], cwd=self.ws).returncode == 0


def check(task: dict, workspace: str, session: _Session | None = None) -> Report:
    """Run the repository's checks on what *task* changed and repair the formatting.

    Never raises: a check that can't run is listed in ``skipped``.
    """
    import config
    from utils.workspace import git_touched_files
    report = Report()
    commit = task.get("original_commit")
    if not config.REPO_CHECKS or not commit:
        return report
    try:
        finder = _Finder(os.path.realpath(workspace), sorted(git_touched_files(workspace, commit)))
        finder.find()
        report.skipped += finder.skipped
        if not finder.checks:
            return report
        session = session or _Session(workspace, commit)
        fixable = [c for c in finder.checks if c.fix or c.fix_all]
        fixed = [c for c, was_clean in session.run(fixable, report)
                 if session.fix(c, was_clean, report.problems[c.name])]
        if fixed:
            # A name can stand for several folders, so run all of that name again.
            names = {c.name for c in fixed}
            for name in names:
                report.problems.pop(name)
            session.run([c for c in fixable if c.name in names], report)
        session.run([c for c in finder.checks if c not in fixable], report)
    except (OSError, ValueError, subprocess.SubprocessError, original_code.OriginalCodeError) as e:
        logger.warning(f"[{task.get('task_id')}] could not run the repository's checks: {e}")
        report.skipped.append(f"the checks could not run ({str(e)[:200]})")
    report.skipped = list(dict.fromkeys(report.skipped))
    if report.ran or report.skipped:
        logger.info(f"[{task.get('task_id')}] repository checks: {report.summary()}")
    return report


def record(db, task_id: str, report: Report) -> None:
    """Keep the result for the pull request text."""
    if db is None:
        return
    try:
        meta = db.get_task_metadata(task_id) or {}
        meta[META_KEY] = report.summary()
        db.set_task_metadata(task_id, meta)
    except Exception as e:  # noqa: BLE001 — information only
        logger.debug(f"[{task_id}] could not save the check results: {e}")


FIX_NOTE = (
    "\nThe task above is done and committed. The repository's own checks (linters, type checkers) "
    "report these NEW problems in the changed code. Fix exactly these and nothing else, without "
    "changing what the code does. Don't change the checks' configuration, and don't silence a "
    "problem with an ignore comment unless it is a false alarm. Then run the affected tests.\n\n")
