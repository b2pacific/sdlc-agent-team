"""Login tokens, and checks that a request comes from this page.

The hub runs commands, so it is never reachable without a token. Browsers don't apply CORS
to WebSockets, so the Origin check stops other websites; the Host check stops DNS rebinding.

Sessions run as the user and can read the user's files. So tokens are never written down, only
their hashes: a session must not be able to log in and approve its own requests.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from pathlib import Path
from urllib.parse import urlparse

DATA_DIR = Path(os.getenv("HUB_DATA") or Path(__file__).resolve().parent.parent / "hub_data")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_KEPT_LOGINS = 50
_valid: set[str] = set()     # hashes


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def write_private(path: Path, text: str) -> None:
    """Replace a file that only this user may read."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    tmp.replace(path)


def new_login(remember: bool = True) -> str:
    """A token for this start of the hub. Remembered ones, as a hash, also work after a restart."""
    store, old = DATA_DIR / "logins.json", DATA_DIR / "secret"
    known = json.loads(store.read_text()) if store.exists() else []
    if old.exists():        # earlier versions kept the token itself; pages using it stay logged in
        known.append(_hash(old.read_text().strip()))
    token = os.environ.pop("HUB_SECRET", "")    # sessions must not inherit it
    if not token:
        token = secrets.token_urlsafe(32)
        if remember:
            known.append(_hash(token))
    known = known[-_KEPT_LOGINS:]
    write_private(store, json.dumps(known))
    old.unlink(missing_ok=True)
    _valid.update(known, [_hash(token)])
    return token


def check_secret(token: str) -> bool:
    given = _hash(token)
    return bool(token) and any([secrets.compare_digest(given, h) for h in _valid])


def host_allowed(host: str | None) -> bool:
    return not host or urlparse(f"//{host}").hostname in _LOCAL_HOSTS


def origin_allowed(origin: str | None, host: str | None) -> bool:
    """No Origin means it isn't a browser page. Otherwise it must be this page."""
    return not origin or (host_allowed(host) and urlparse(origin).netloc == host)
