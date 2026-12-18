"""Environment for subprocesses that run LLM-chosen commands or LLM-written code.

Every command an agent picks (``run_command``, ``run_workspace_command``, QA and
verifier test runs, the compile gate running ``npm run build`` etc.) used to
inherit the orchestrator's full environment, including OPENAI/ANTHROPIC API
keys, ``GITHUB_TOKEN``/``GH_TOKEN`` and a git config that rewrites github.com
URLs to embed the token. Agents also read untrusted content (GitHub issues,
web pages), so a prompt injection could ask for ``env`` or ``git push`` and get
the user's credentials.

``scrubbed_env()`` returns a copy of the environment with:

- secret-looking variables removed (API keys, tokens, passwords, cloud creds);
- git configured with no credential helper, no system config, no prompts and
  hooks disabled, so git cannot pick up stored credentials on its own;
- ``gh`` pointed at an empty config dir so it is not logged in;
- ``SSH_AUTH_SOCK`` removed so the user's SSH agent cannot authenticate pushes.

On its own this is a credential boundary, not a sandbox; ``utils/sandbox.py``
adds the filesystem/network confinement (hiding files like ``~/.netrc``).

The orchestrator's own local git operations use ``trusted_git_env()`` (also
credential-free). Only ``git_manager._git_env()`` carries credentials, for
operations that genuinely need them (remote pushes in the delivery stage).
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading

# Variables kept even though they match a secret-ish pattern.
_ALLOW = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE",
    "TERM", "TMPDIR", "TZ", "PWD",
})

# Exact names that are always removed.
_DENY_EXACT = frozenset({
    "SSH_AUTH_SOCK", "SSH_AGENT_PID",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GIT_ASKPASS", "SSH_ASKPASS",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_COUNT",
    "NETRC", "DOCKER_AUTH_CONFIG",
})

# Name patterns that are removed (case-insensitive).
_DENY_RE = re.compile(
    r"(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_?KEY|AUTH"
    r"|^AWS_|^AZURE_|^GCP_|^GOOGLE_|^OPENAI_|^ANTHROPIC_|^CLAUDE_CODE_OAUTH"
    r"|^GH_|^GITHUB_|^GITLAB_|^SLACK_|^TWITTER_|^LINKEDIN_|^MEDIUM_|^NPM_|^PYPI_"
    r"|^GIT_CONFIG_KEY_|^GIT_CONFIG_VALUE_|^CHAT_SECRET)",
    re.IGNORECASE,
)

_lock = threading.Lock()
_git_config_path: str | None = None
_gh_config_dir: str | None = None


def is_secret_var(name: str) -> bool:
    if name in _ALLOW:
        return False
    return name in _DENY_EXACT or bool(_DENY_RE.search(name))


def _identity() -> tuple[str, str]:
    """Commit identity for agent-run git commands."""
    from config import GIT_AUTHOR_NAME, GIT_AUTHOR_EMAIL, GIT_IDENTITY
    if GIT_IDENTITY == "user":
        def _get(key: str) -> str:
            try:
                r = subprocess.run(
                    ["git", "config", "--global", "--get", key],
                    capture_output=True, text=True, timeout=5,
                )
                return r.stdout.strip()
            except Exception:
                return ""
        return (_get("user.name") or GIT_AUTHOR_NAME,
                _get("user.email") or GIT_AUTHOR_EMAIL)
    return GIT_AUTHOR_NAME, GIT_AUTHOR_EMAIL


def _autocrlf() -> str:
    """The user's effective core.autocrlf.

    The scrubbed env ignores the user's and system git config. Git for Windows
    sets autocrlf=true there; without it every CRLF file in a repo the user
    cloned looks modified, and agents would commit whole-file line-ending diffs.
    """
    try:
        r = subprocess.run(["git", "config", "--get", "core.autocrlf"],
                           cwd=tempfile.gettempdir(),
                           capture_output=True, text=True, timeout=5)
        value = r.stdout.strip().lower()
    except Exception:
        value = ""
    return value if value in ("true", "input", "false") else "false"


def _scrubbed_git_config() -> str:
    global _git_config_path
    with _lock:
        if _git_config_path and os.path.exists(_git_config_path):
            return _git_config_path
        name, email = _identity()
        content = (
            "[user]\n"
            f"\tname = {name}\n"
            f"\temail = {email}\n"
            "[credential]\n"
            "\thelper = \n"
            "[core]\n"
            "\thooksPath = /dev/null\n"
            "\taskPass = \n"
            f"\tautocrlf = {_autocrlf()}\n"
            "[init]\n"
            "\tdefaultBranch = main\n"
        )
        fd, path = tempfile.mkstemp(prefix="agent-scrubbed-gitconfig-", suffix=".cfg")
        with os.fdopen(fd, "w") as f:
            f.write(content)
        _git_config_path = path
        return path


def _empty_gh_config_dir() -> str:
    global _gh_config_dir
    with _lock:
        if _gh_config_dir and os.path.isdir(_gh_config_dir):
            return _gh_config_dir
        _gh_config_dir = tempfile.mkdtemp(prefix="agent-gh-config-")
        return _gh_config_dir


def scrubbed_env(base: dict | None = None) -> dict:
    """Return an environment safe to hand to LLM-chosen commands."""
    src = dict(os.environ if base is None else base)
    env = {k: v for k, v in src.items() if not is_secret_var(k)}
    name, email = _identity()
    env.update({
        "GIT_CONFIG_GLOBAL": _scrubbed_git_config(),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
        "GH_CONFIG_DIR": _empty_gh_config_dir(),
        "GH_PROMPT_DISABLED": "1",
    })
    return env


# Repo-config settings that make git execute programs. Forced off (via the
# GIT_CONFIG_* env scope, which beats repo config) for every git process the
# orchestrator runs itself, so a value an agent planted in .git/config can't
# turn a routine status/commit/stash into code execution.
GIT_SAFETY_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("core.hooksPath", "/dev/null"),
    ("core.fsmonitor", "false"),
    ("commit.gpgSign", "false"),
    ("tag.gpgSign", "false"),
    ("core.pager", "cat"),
    ("core.editor", "true"),
    ("sequence.editor", "true"),
)


def apply_git_safety(env: dict) -> dict:
    """Return *env* with GIT_CONFIG_* set to GIT_SAFETY_OVERRIDES only."""
    for key in list(env):
        if key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")) or key == "GIT_CONFIG_COUNT":
            del env[key]
    env["GIT_CONFIG_COUNT"] = str(len(GIT_SAFETY_OVERRIDES))
    for i, (k, v) in enumerate(GIT_SAFETY_OVERRIDES):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    return env


def trusted_git_env() -> dict:
    """Env for the orchestrator's own *local* git operations.

    Credential-free (local ops never need a token) and with the execution
    vectors in GIT_SAFETY_OVERRIDES disabled.
    """
    return apply_git_safety(scrubbed_env())
