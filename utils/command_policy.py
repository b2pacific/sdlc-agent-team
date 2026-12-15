"""Policy check for shell commands chosen by an LLM agent.

Before this module, ``RiskChecker`` and the seeded risk rules existed but no
production code path called them: ``run_command`` / ``run_workspace_command``
executed whatever the model asked for. Every agent shell command now goes
through ``check_command()`` first.

Three layers, evaluated in order:

1. **Hard deny** — never allowed, no approval possible: privilege escalation,
   destructive or history-rewriting pushes, piping downloads into a shell,
   deleting or redirecting into paths outside the allowed roots, and dropping a
   database.
2. **Read-only mode** — for ``run_workspace_command``, which agents are told is
   read-only. Commands that change the repository's files or git state are
   refused. Builds, tests, linters and clones into temp dirs are still allowed
   because reviewers and evidence collectors rely on them.
3. **Risk rules** — the DB ``risk_rules`` table (seeded from
   ``DEFAULT_RISK_RULES``) evaluated by ``RiskChecker``. A match is sent through
   ``approval_gate.request_approval`` (honouring ``approval_policies``). With no
   task/DB context the check fails closed: a rule match is denied.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import dataclass

from utils.risk_checker import _split_command

logger = logging.getLogger(__name__)

# Canonical default rules. main.py seeds these into the DB on first start.
DEFAULT_RISK_RULES = [
    ("command_pattern", r"\brm\s",
     "Shell rm — may delete pre-existing files"),
    ("command_pattern", r"\brmdir\s",
     "Shell rmdir — may delete pre-existing directories"),
    ("command_pattern", r"shutil\.rmtree",
     "Python shutil.rmtree — recursive deletion"),
    ("command_pattern", r"git\s+push",
     "Git push — may overwrite existing remote branch"),
    ("command_pattern", r"git\s+push.*--force",
     "Git force-push — destructive remote overwrite"),
    ("command_pattern", r"gh\s+pr\s+create",
     "GitHub PR creation — creates a visible external artifact"),
    ("command_pattern", r"DROP\s+TABLE",
     "SQL DROP TABLE — destructive database operation"),
    ("command_pattern", r"DROP\s+DATABASE",
     "SQL DROP DATABASE — destructive database operation"),
    # Windows: agent commands run through cmd.exe, where rm/rmdir are not the
    # usual delete commands. These always ask (no agent-created-file shortcut).
    ("command_pattern", r"(^|[\s;&|(])(del|erase)\s",
     "Windows del/erase — may delete pre-existing files"),
    ("command_pattern", r"(^|[\s;&|(])rd\s",
     "Windows rd — may delete pre-existing directories"),
    ("command_pattern", r"\bRemove-Item\b",
     "PowerShell Remove-Item — may delete pre-existing files"),
]

# Patterns of rules that protect against irreversible damage. The audit loop
# must never disable these, whatever their approval rate.
PROTECTED_RULE_PATTERNS = frozenset({
    r"git\s+push.*--force",
    r"DROP\s+TABLE",
    r"DROP\s+DATABASE",
    r"shutil\.rmtree",
})


@dataclass
class PolicyDecision:
    allowed: bool
    reason: str = ""

    def as_error(self) -> dict:
        return {
            "error": f"Command blocked by policy: {self.reason}",
            "returncode": 126,
            "policy_blocked": True,
        }


ALLOW = PolicyDecision(True)

# ---------------------------------------------------------------------------
# Layer 1: hard deny
# ---------------------------------------------------------------------------

_HARD_DENY = [
    (re.compile(r"(^|[\s;&|(`])(sudo|doas|su)\s"), "privilege escalation (sudo/su)"),
    (re.compile(r"\bgit\s+push\b[^;&|]*\s(--force\b|--force-with-lease\b|-f\b|--mirror\b|--delete\b|-d\b|--prune\b)"),
     "force/mirror/delete push rewrites or destroys remote history"),
    (re.compile(r"\bgit\s+push\b[^;&|]*\s\+\S"), "force push via +refspec"),
    (re.compile(r"\bgit\s+push\b[^;&|]*\s:\S"), "remote branch deletion via :refspec"),
    (re.compile(r"\b(curl|wget)\b[^|;&]*\|\s*(sudo\s+)?(ba|z|da|k)?sh\b"),
     "piping a download into a shell"),
    (re.compile(r"\b(curl|wget)\b[^|;&]*\|\s*(python3?|perl|ruby|node)\b"),
     "piping a download into an interpreter"),
    (re.compile(r"DROP\s+DATABASE", re.IGNORECASE), "dropping a database"),
    (re.compile(r"\bmkfs(\.\w+)?\b|\bdd\s+[^;&|]*of=/dev/"), "writing to a block device"),
    (re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:"), "fork bomb"),
    (re.compile(r"\bgh\s+(repo\s+delete|secret|auth)\b"), "gh repo deletion / secrets / auth"),
    (re.compile(r"(^|[\s;&|(`])(printenv|env)\s*($|[;&|])"), "dumping the environment"),
]

# Shell redirection to a file: `> path`, `>> path`, `2> path`. Skips `>&`.
_REDIRECT_RE = re.compile(r"(?<![<>])\d*>>?(?!&)\s*([^\s;&|()<>]+)")
_TEE_RE = re.compile(r"\btee\s+(?:-a\s+|--append\s+)*([^\s;&|()]+)")
_RM_RE = re.compile(r"(?:^|[\s;&|(`])(rm|rmdir)\s+([^;&|]*)")

_SPECIAL_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
                             | ({"nul", "NUL"} if os.name == "nt" else set()))


def _allowed_roots(workspace: str) -> list[str]:
    roots = [os.path.realpath(workspace)] if workspace else []
    roots.append(os.path.realpath(tempfile.gettempdir()))
    roots.extend([os.path.realpath("/tmp"), os.path.realpath("/var/tmp")])
    try:
        from utils.tool_runner import ToolRunner
        roots.extend(os.path.realpath(r) for r in ToolRunner._write_allowlist())
    except Exception:
        pass
    return [r for r in roots if r]


def _resolve(target: str, workspace: str) -> str:
    target = target.strip("'\"")
    # Expand ~ and $VARS the way the shell would (against the real env, which
    # still has HOME etc.). An unknown $VAR is left as-is and resolves inside
    # the workspace, which is what the shell would do for an empty prefix too.
    # Windows normally has no HOME variable, so treat it as ~ everywhere.
    target = re.sub(r"^\$(HOME\b|\{HOME\})", "~", target)
    target = os.path.expanduser(os.path.expandvars(target))
    if not os.path.isabs(target):
        target = os.path.join(workspace or os.getcwd(), target)
    return os.path.realpath(target)


def _inside(path: str, roots: list[str]) -> bool:
    # normcase: Windows paths are case-insensitive (no-op elsewhere).
    path = os.path.normcase(path)
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep)
               for r in map(os.path.normcase, roots))


def _write_targets(command: str) -> list[str]:
    targets = [m.group(1) for m in _REDIRECT_RE.finditer(command)]
    targets += [m.group(1) for m in _TEE_RE.finditer(command)]
    return [t for t in targets if t and t not in _SPECIAL_TARGETS]


def _rm_targets(command: str) -> list[str]:
    out: list[str] = []
    for m in _RM_RE.finditer(command):
        try:
            toks = _split_command(m.group(2))
        except ValueError:
            toks = m.group(2).split()
        if os.name == "nt":  # cmd.exe switches: rmdir /s /q
            toks = [t for t in toks if not re.fullmatch(r"/[A-Za-z]", t)]
        out.extend(t for t in toks if not t.startswith("-"))
    return out


def _hard_deny(command: str, workspace: str) -> PolicyDecision:
    for pattern, reason in _HARD_DENY:
        if pattern.search(command):
            return PolicyDecision(False, reason)

    roots = _allowed_roots(workspace)
    for target in _rm_targets(command):
        if target in ("/", "~", "$HOME", "${HOME}", "*", "/*", "~/*"):
            return PolicyDecision(False, f"deleting {target!r}")
        if not _inside(_resolve(target, workspace), roots):
            return PolicyDecision(False, f"deleting {target!r} outside the workspace")
    for target in _write_targets(command):
        if not _inside(_resolve(target, workspace), roots):
            return PolicyDecision(False, f"writing to {target!r} outside the workspace")
    return ALLOW


# ---------------------------------------------------------------------------
# Layer 2: read-only mode
# ---------------------------------------------------------------------------

_MUTATING = [
    (re.compile(r"(^|[\s;&|(`])(rm|rmdir|mv|cp|mkdir|touch|chmod|chown|ln|truncate|unlink)\s"),
     "file-mutating command"),
    # cmd.exe / PowerShell equivalents, only at the start of a command so that
    # `findstr del file` is still a read.
    (re.compile(r"(?:^|[;&|(])\s*(del|erase|rd|md|move|copy|xcopy|robocopy|ren|rename|mklink|"
                r"Remove-Item|Move-Item|Copy-Item|New-Item|Set-Content|Add-Content|Out-File)\s",
                re.IGNORECASE),
     "file-mutating command"),
    (re.compile(r"\bsed\s+(-\w*i|--in-place)"), "in-place edit (sed -i)"),
    (re.compile(r"\bperl\s+-\w*i"), "in-place edit (perl -i)"),
    (re.compile(r"\bgit\s+(commit|push|reset|checkout|switch|restore|clean|rebase|merge|"
                r"stash|add|rm|mv|apply|am|cherry-pick|revert|pull|tag|branch\s+-[dDmM]|"
                r"config|remote\s+(add|set-url|remove))\b"),
     "git command that changes repository state"),
]


_QUOTED_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")


def _strip_quoted(command: str) -> str:
    """Blank out quoted strings so `grep "a->b"` isn't read as a redirect."""
    return _QUOTED_RE.sub("''", command)


def _read_only_violation(command: str, workspace: str) -> PolicyDecision:
    command = _strip_quoted(command)
    for pattern, reason in _MUTATING:
        if pattern.search(command):
            return PolicyDecision(
                False,
                f"{reason} — run_workspace_command is read-only; use run_command "
                f"if your role allows changes",
            )
    ws = os.path.realpath(workspace) if workspace else ""
    if ws:
        for target in _write_targets(command):
            if _inside(_resolve(target, workspace), [ws]):
                return PolicyDecision(
                    False,
                    f"redirecting output into the workspace ({target!r}) — "
                    f"run_workspace_command is read-only",
                )
    return ALLOW


# ---------------------------------------------------------------------------
# Layer 3: DB risk rules → approval gate
# ---------------------------------------------------------------------------

def _risk_rules(command: str, workspace: str, task_id: str, agent: str, db) -> PolicyDecision:
    if db is None:
        # Fail closed: evaluate the built-in defaults and deny on any match.
        for _ctype, pattern, description in DEFAULT_RISK_RULES:
            if re.search(pattern, command, re.IGNORECASE):
                return PolicyDecision(
                    False, f"{description} (needs approval, but no task context is available)"
                )
        return ALLOW

    from utils.risk_checker import RiskChecker
    try:
        violation = RiskChecker(db=db, task_id=task_id, workspace=workspace).check_command(command)
    except Exception as e:
        logger.warning("[%s] risk check failed (%s) — denying command", task_id, e)
        return PolicyDecision(False, f"risk check failed: {e}")
    if violation is None:
        return ALLOW

    from utils.approval_gate import request_approval
    try:
        approved = request_approval(task_id, agent, violation, db, action_type="command")
    except Exception as e:
        logger.warning("[%s] approval request failed (%s) — denying command", task_id, e)
        approved = False
    if approved:
        return ALLOW
    return PolicyDecision(False, f"{violation.description} — approval was not granted")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def check_command(command: str, workspace: str, *, read_only: bool = False,
                  task_id: str = "", agent: str = "", db=None) -> PolicyDecision:
    """Decide whether an agent may run *command* in *workspace*."""
    if not command or not command.strip():
        return ALLOW
    decision = _hard_deny(command, workspace)
    if not decision.allowed:
        return decision
    if read_only:
        decision = _read_only_violation(command, workspace)
        if not decision.allowed:
            return decision
    return _risk_rules(command, workspace, task_id, agent, db)
