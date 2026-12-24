"""Looks for passwords and keys in what is about to be published.

Delivery runs ``scan_unpublished`` before every push. A push sends every commit GitHub
doesn't have yet, so all of them are checked: a key that a later commit removes again
would still be public. The check fails closed: if git can't list the changes, nothing is
pushed.

Findings never contain the secret, only where it is and an id. A person who has checked a
finding can let it through by putting the id in SECRET_SCAN_ALLOW. There is no marker for
use in the code, because the agents write the code.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass

_PATTERNS = [(name, re.compile(rx)) for name, rx in (
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:\\r|\\n|[\s\"'+,])*"
                    r"(?:[\w-]+: [^\n]*\s+)*[A-Za-z0-9+/=]{20,}"),
    ("AWS access key", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    ("GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})"),
    ("GitLab token", r"\bglpat-[\w-]{20,}"),
    ("Anthropic or OpenAI key", r"\bsk-(?:ant-|proj-|svcacct-)[\w-]{20,}|\bsk-[A-Za-z0-9]{40,}"),
    ("Slack token", r"\bxox[abeoprs]-[\w-]{20,}|https://hooks\.slack\.com/services/T\w+/B\w+/\w{20,}"),
    ("Google API key", r"\bAIza[\w-]{35}"),
    ("Stripe key", r"\b[rs]k_live_[A-Za-z0-9]{20,}"),
    ("npm token", r"\bnpm_[A-Za-z0-9]{36}\b"),
    ("PyPI token", r"\bpypi-[\w-]{50,}"),
    ("password in a URL", r"\b[a-z][a-z0-9+.-]*://[^\s:/@\"'<>{}$]+:(?P<v>[^\s:/@\"'<>{}$]{8,})@"),
)]
# name = "value": only values that look random, and not in tests, where made-up ones are normal.
_ASSIGNED = re.compile(
    r"(?i)[\w.-]*(?:passw(?:or)?d|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)[\w-]*"
    r"[\"']?\s*(?::=|=>|[:=])\s*[\"'`](?P<v>[^\s\"'`]{16,})[\"'`]")
_PLACEHOLDER = re.compile(r"(?i)example|dummy|fake|placeholder|change[_-]?me|your[_-]|redacted|"
                          r"\$\{|\{\{|<[a-z]|%\(|xxxx|0123456789|1234567890")
_TEST_PATH = re.compile(r"(?i)(^|/)(tests?|spec|specs|__tests__|fixtures|testdata)/|"
                        r"(^|/)test_[^/]*$|[._-](test|spec)\.\w+$|(^|/)conftest\.py$")
_SECRET_FILE = re.compile(
    r"(?i)(^|/)(\.env(\.(?!example$|sample$|template$|dist$|defaults?$)[\w.-]+)?|\.netrc|\.pgpass|"
    r"\.git-credentials|id_(rsa|dsa|ecdsa|ed25519)|[^/]+\.(p12|pfx|jks|keystore|ppk))$")
_SECRET_NAME = re.compile(r"(?i)key|token|secret|passw|credential")


class ScanError(RuntimeError):
    """The changes could not be checked."""


@dataclass(frozen=True)
class Finding:
    kind: str
    path: str
    line: int
    commit: str
    id: str

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{self.kind} in {where} (commit {self.commit[:8]}, id {self.id})"


def _own_values() -> dict[str, str]:
    """This machine's own secrets, from the environment (.env is loaded into it)."""
    return {value: name for name, value in os.environ.items()
            if _SECRET_NAME.search(name) and len(value) >= 12 and not value.isdigit()
            and not re.search(r"\s|^[/~.]|^[A-Za-z]:\\", value)}


def _random_looking(value: str) -> bool:
    if not (re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
        return False
    entropy = -sum(n / len(value) * math.log2(n / len(value))
                   for n in (value.count(c) for c in set(value)))
    return entropy >= 3.5


def _id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:12]


def _allowed() -> set[str]:
    import config
    return set(re.split(r"[\s,]+", config.SECRET_SCAN_ALLOW.strip())) - {""}


def _matches(text: str, path: str = "") -> list[tuple[str, int, int, str]]:
    """(kind, start, end, id) of everything in *text* that looks like a secret."""
    found = []
    for value, name in _own_values().items():
        at = text.find(value)
        while at >= 0:
            found.append((f"the value of {name}", at, at + len(value), _id(value)))
            at = text.find(value, at + len(value))
    for kind, rx in _PATTERNS:
        for m in rx.finditer(text):
            group = "v" if "v" in rx.groupindex else 0
            value = m.group(group)
            if kind == "password in a URL" and re.fullmatch(r"[a-z]+|[A-Z_]+", value):
                continue        # user:password@ in a sample
            if len(set(value)) >= 6 and not _PLACEHOLDER.search(value):
                found.append((kind, *m.span(group), _id(value)))
    if not _TEST_PATH.search(path):
        for m in _ASSIGNED.finditer(text):
            if _random_looking(m["v"]) and not _PLACEHOLDER.search(m["v"]):
                found.append(("password or key", *m.span("v"), _id(m["v"])))
    allowed, kept = _allowed(), []
    for f in found:         # the first, most specific kind wins where two overlap
        if f[3] not in allowed and not any(f[1] < k[2] and k[1] < f[2] for k in kept):
            kept.append(f)
    return kept


def redact(text: str) -> str:
    """*text* with everything that looks like a secret taken out."""
    for kind, start, end, _ in sorted(_matches(text), key=lambda f: -f[1]):
        text = f"{text[:start]}[removed: {kind}]{text[end:]}"
    return text


def scan_unpublished(workspace: str, published_refs: tuple[str, ...] = ("refs/remotes/origin",)
                     ) -> list[Finding]:
    """Check every commit on HEAD that isn't on *published_refs* yet."""
    from agents.coding.git_manager import _run

    def git(*args: str) -> str:
        r = _run(["git", "-c", "core.quotePath=false", *args], cwd=workspace)
        if r.returncode != 0:
            raise ScanError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    known = git("for-each-ref", "--format=%(refname)", *published_refs).split()
    commits = ["HEAD", "--not", *known]
    found: dict[tuple[str, str], Finding] = {}

    def add(kind, path, line, commit, id_):
        found.setdefault((path, id_), Finding(kind, path, line, commit, id_))

    for entry in git("log", "--format=%x00%H%n%B", *commits).split("\0")[1:]:
        commit, _, message = entry.partition("\n")
        for kind, _, _, id_ in _matches(message):
            add(kind, "the commit message", 0, commit, id_)

    # --text: a file marked as binary is checked too. --cc: for a merge, only what
    # differs from both sides, so the base branch's own code isn't checked again.
    log = git("log", "-p", "--cc", "--text", "--unified=0", "--no-color", "--no-renames",
              "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
              "--format=%x00%H", *commits)
    commit = path = ""
    added: list[tuple[int, str]] = []
    line_no, parents, in_hunk, new_file = 0, 1, False, False

    def check():
        text, starts, pos = "\n".join(t for _, t in added), [], 0
        for number, t in added:
            starts.append((pos, number))
            pos += len(t) + 1
        for kind, start, _, id_ in _matches(text, path):
            add(kind, path, next(n for p, n in reversed(starts) if p <= start), commit, id_)
        added.clear()

    for line in log.split("\n"):
        if line.startswith("\0"):
            check()
            commit, in_hunk = line[1:], False
        elif line.startswith("diff "):
            check()
            in_hunk = new_file = False
        elif not in_hunk and line.startswith("new file mode"):
            new_file = True
        elif not in_hunk and line.startswith("+++ "):
            path = line[4:].strip().strip('"').removeprefix("b/")
            if new_file and _SECRET_FILE.search(path) and (i := _id(f"file:{path}")) not in _allowed():
                add("a file that usually holds secrets", path, 0, commit, i)
        elif m := re.match(r"(@@+) .*?\+(\d+)", line):
            parents, line_no, in_hunk = len(m[1]) - 1, int(m[2]), True
        elif in_hunk:
            prefix = line[:parents]
            if "-" in prefix and not prefix.strip(" -"):
                continue
            # A line without a prefix is the rest of one that holds a carriage return.
            has_prefix = bool(prefix) and not prefix.strip(" +")
            added.append((line_no, line[parents:] if has_prefix else line))
            line_no += has_prefix
    check()
    return list(found.values())
