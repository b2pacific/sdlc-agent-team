"""Checks on what a hub session is about to publish, run before its shell commands.

- ``git push``: every unpublished commit is scanned for secrets; a finding blocks the push.
- Force pushes, deletions, pushes to the main branch and ``gh pr merge`` always ask the
  user, even when the user has allowed pushes in general.

This catches mistakes. It is not a sandbox: a script that pushes is not seen.
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex

from hub import secret_scan
from hub.gitrepo import GitError, git

_GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
_PUSH_VALUE_OPTIONS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
_MAKES_COMMITS = {"commit", "merge", "rebase", "cherry-pick", "am", "revert", "pull", "reset", "checkout", "switch"}
_SHELLS = {"bash", "sh", "zsh", "eval", "xargs"}
_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!", "{", "time", "coproc"}
_WRAPPERS = {"env", "command", "builtin", "exec", "nohup", "sudo", "doas", "nice", "timeout", "gtimeout", "noglob",
             "caffeinate", "stdbuf", "setsid", "arch"}
_GH_VALUE_OPTIONS = {"-R", "--repo", "--hostname"}
_MERGES = re.compile(r"/merges?\b|mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest|mergeBranch")
_MERGE_REASON = "This merges a pull request."
_ALONE = "Run git push as a command of its own, with the branch name written out, so it can be checked."


class Blocked(Exception):
    pass


def _segments(command: str) -> list[list[str]]:
    """The simple commands in a shell line, without redirections."""
    lexer = shlex.shlex(command.replace("\\\n", " "), posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    out, current, skip = [], [], False
    for token in lexer:
        if token and not token.strip("();<>|&\n"):
            if token[0] in "<>":
                if current and current[-1].isdigit():
                    current.pop()
                skip = True
            else:
                out.append(current)
                current = []
        elif skip:
            skip = False
        else:
            current.append(token)
    return [s for s in [*out, current] if s]


def _program(words: list[str]) -> list[str]:
    """The command that really runs: without assignments, shell keywords and wrappers like env."""
    while words:
        if re.match(r"\w+=", words[0]) or words[0] in _KEYWORDS:
            words = words[1:]
        elif os.path.basename(words[0]) in _WRAPPERS:
            names = [os.path.basename(w) for w in words]
            inner = next((i for i, n in enumerate(names) if i and n in {"git", "gh", *_SHELLS}), None)
            if inner is None:
                break
            words = words[inner:]
        else:
            break
    return [os.path.basename(words[0]), *words[1:]] if words else []


def _gh_words(args: list[str]) -> list[str]:
    """The subcommand and arguments of gh, without options, which may come before it."""
    words, rest = [], iter(args)
    for a in rest:
        if a in _GH_VALUE_OPTIONS:
            next(rest, None)
        elif not a.startswith("-"):
            words.append(a)
    return words


def _check_push(folder: str, args: list[str]) -> str:
    """Scan one push. Returns why the user must confirm it, or ""."""
    if any("$" in a or "`" in a for a in args):
        raise Blocked(_ALONE)
    force = delete = everything = False
    places, words = [], iter(args)
    for a in words:
        if a in _PUSH_VALUE_OPTIONS:
            next(words, None)
        elif a.startswith("--force") or re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", a):
            force = True
        elif a in ("-d", "--delete"):
            delete = True
        elif a in ("--all", "--branches", "--mirror", "--tags"):
            everything = True
        elif not a.startswith("-"):
            places.append(a)
    remote, refspecs = (places[0] if places else "origin"), places[1:]
    force = force or any(r.startswith("+") for r in refspecs)
    pairs = [r.lstrip("+").partition(":") for r in refspecs]
    delete = delete or any(colon and not src for src, colon, _ in pairs)
    try:
        branch = git(folder, "branch", "--show-current").strip()
        sources = [] if delete else [src for src, _, _ in pairs] or ["HEAD"]
        revs = [git(folder, "rev-parse", "--verify", f"{src}^{{commit}}").strip() for src in sources]
    except GitError as e:
        raise Blocked(f"Not pushed: {e}") from e
    if everything:
        revs += ["--branches", "--tags"]
    if revs:
        try:
            found = secret_scan.scan_unpublished(folder, tuple(revs))
        except secret_scan.ScanError as e:
            raise Blocked(f"Not pushed: could not check the commits for secrets ({e}).") from e
        if found:
            more = f" and {len(found) - 10} more" if len(found) > 10 else ""
            raise Blocked(
                "Not pushed, because the commits seem to contain secrets: " + "; ".join(map(str, found[:10])) + more
                + ". Removing them in a new commit isn't enough: they would stay in the history. Tell the user. If a "
                  "finding is harmless, only the user can allow it, by starting the hub with its id in SECRET_SCAN_ALLOW.")
    if delete:
        return "This deletes a remote branch."
    if force:
        return "This force push can overwrite work on the remote."
    try:
        default = git(folder, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD").strip().partition("/")[2]
    except GitError:
        default = ""
    targets = {(dst or src).removeprefix("refs/heads/") for src, _, dst in pairs} or {branch}
    targets = {branch if t == "HEAD" else t for t in targets}
    if everything or targets & {"main", "master", default} - {""}:
        return "This pushes straight to the main branch."
    return ""


def review(command: str, folder: str) -> str:
    """Raise Blocked, return why the user must confirm, or return "" for no objection."""
    mentions_push = re.search(r"\bgit\b.*\bpush\b", command, re.S)
    if not mentions_push and not re.search(r"\bgh\b", command):
        return ""
    try:
        segments = [_program(s) for s in _segments(command)]
    except ValueError:
        if mentions_push:
            raise Blocked(_ALONE) from None
        return ""
    confirm, changed = "", False
    for words in filter(None, segments):
        name, args = words[0], words[1:]
        if name == "cd":
            folder = os.path.join(folder, os.path.expanduser(args[0])) if args else os.path.expanduser("~")
        elif name in _SHELLS and re.search(r"\bgit\b.*\bpush\b", " ".join(args), re.S):
            raise Blocked(_ALONE)
        elif name in _SHELLS and re.search(r"\bgh\b.*\bmerge|\bgh\b.*" + _MERGES.pattern, " ".join(args), re.S):
            confirm = confirm or _MERGE_REASON
        elif name == "git":
            where = folder
            while args and args[0].startswith("-"):
                if args[0] == "-C" and len(args) > 1:
                    where = os.path.join(where, os.path.expanduser(args[1]))
                args = args[2 if args[0] in _GIT_VALUE_OPTIONS else 1:]
            if args and args[0] == "push":
                if changed:
                    raise Blocked("Commit first, then push in a separate command: the commits are checked before a push.")
                confirm = confirm or _check_push(where, args[1:])
            changed = changed or bool(args) and args[0] in _MAKES_COMMITS
        elif name == "gh" and len(gh := _gh_words(args)) > 1:
            if gh[:2] == ["pr", "merge"] or gh[0] == "api" and _MERGES.search(" ".join(args)):
                confirm = confirm or _MERGE_REASON
            elif gh[1] in ("create", "comment", "edit", "review") and (kinds := secret_scan.kinds_in(command)):
                raise Blocked(f"Not sent: the text seems to contain a secret ({', '.join(kinds)}).")
    return confirm


async def before_bash(data, _tool_use_id, _context) -> dict:
    """PreToolUse hook for hub sessions."""
    try:
        reason = await asyncio.to_thread(review, str(data["tool_input"].get("command", "")), data.get("cwd") or ".")
        decision = "ask"
    except Blocked as e:
        decision, reason = "deny", str(e)
    return _decide(decision, reason)


async def before_merge_tool(_data, _tool_use_id, _context) -> dict:
    """The same for connectors that can merge, such as GitHub's."""
    return _decide("ask", _MERGE_REASON)


def _decide(decision: str, reason: str) -> dict:
    if not reason:
        return {}   # the user's normal permission rules decide
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}
