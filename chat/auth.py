"""Authentication and origin checks for the chat server.

The chat UI can submit tasks to agents that run shell commands and can approve
risky actions, so it must never be reachable without a secret:

- ``chat_secret()`` returns ``CHAT_SECRET`` when set; otherwise it generates a
  random secret once and keeps it in ``.chat_secret`` (mode 0600) next to the
  project, so auth is always on. ``main.py`` logs a one-click login URL.
- ``origin_allowed()`` / ``host_allowed()`` stop other websites in the user's
  browser from driving the server: browsers do not apply CORS to WebSockets, so
  without an Origin check any page could open ``ws://localhost:8000/ws``. The
  Host check blocks DNS-rebinding.
"""
from __future__ import annotations

import os
import secrets
import threading
from urllib.parse import urlparse

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET_FILE = os.path.join(_PROJECT_ROOT, ".chat_secret")

_lock = threading.Lock()
_cached: str | None = None

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def chat_secret() -> str:
    global _cached
    with _lock:
        if _cached:
            return _cached
        from config import CHAT_SECRET
        if CHAT_SECRET:
            _cached = CHAT_SECRET
            return _cached
        try:
            with open(SECRET_FILE) as f:
                value = f.read().strip()
            if value:
                _cached = value
                return _cached
        except FileNotFoundError:
            pass
        value = secrets.token_urlsafe(32)
        fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value + "\n")
        _cached = value
        return _cached


def check_secret(token: str) -> bool:
    return bool(token) and secrets.compare_digest(token, chat_secret())


def _extra_hosts() -> set[str]:
    from config import CHAT_ALLOWED_ORIGINS, CHAT_HOST
    hosts = set(_LOCAL_HOSTS)
    if CHAT_HOST and CHAT_HOST not in ("0.0.0.0", "::"):
        hosts.add(CHAT_HOST.lower())
    for origin in CHAT_ALLOWED_ORIGINS:
        h = urlparse(origin).hostname
        if h:
            hosts.add(h.lower())
    return hosts


def host_allowed(host_header: str | None) -> bool:
    """Reject requests whose Host is not this server (DNS rebinding)."""
    if not host_header:
        return True
    host = host_header.strip().lower()
    if host.startswith("["):
        host = host.split("]", 1)[0] + "]"
    else:
        host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return host in _extra_hosts()


def origin_allowed(origin: str | None, host_header: str | None) -> bool:
    """Allow non-browser clients (no Origin) and same-origin browser requests."""
    if not origin:
        return True
    from config import CHAT_ALLOWED_ORIGINS
    if origin in CHAT_ALLOWED_ORIGINS:
        return True
    parsed = urlparse(origin)
    if not parsed.hostname:
        return False
    # Same-origin: the page was served by this server.
    if host_header and parsed.netloc.lower() == host_header.strip().lower():
        return host_allowed(host_header)
    return False
