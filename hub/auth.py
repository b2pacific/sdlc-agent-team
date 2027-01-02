"""Login secret, and checks that a request comes from this page.

The hub runs commands, so it is never reachable without a secret. Browsers don't apply CORS
to WebSockets, so the Origin check stops other websites; the Host check stops DNS rebinding.
"""
from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

DATA_DIR = Path(os.getenv("HUB_DATA") or Path(__file__).resolve().parent.parent / "hub_data")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


@lru_cache(maxsize=1)
def hub_secret() -> str:
    """HUB_SECRET, or a random one kept in hub_data/secret."""
    if value := os.environ.pop("HUB_SECRET", ""):   # sessions must not inherit it
        return value
    path = DATA_DIR / "secret"
    try:
        if value := path.read_text().strip():
            return value
    except FileNotFoundError:
        pass
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(32)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(value + "\n")
    return value


def check_secret(token: str) -> bool:
    return bool(token) and secrets.compare_digest(token.encode(), hub_secret().encode())


def host_allowed(host: str | None) -> bool:
    return not host or urlparse(f"//{host}").hostname in _LOCAL_HOSTS


def origin_allowed(origin: str | None, host: str | None) -> bool:
    """No Origin means it isn't a browser page. Otherwise it must be this page."""
    return not origin or (host_allowed(host) and urlparse(origin).netloc == host)
