"""Find the Claude Code sessions running outside the hub."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal

logger = logging.getLogger(__name__)
_STATUS = {"busy": "working", "idle": "idle"}


def claude_path() -> str | None:
    return shutil.which("claude")


class CloseError(Exception):
    """A terminal session was not closed, with the reason for the user."""


async def _ps(pid: int, column: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        "ps", "-ww", "-o", f"{column}=", "-p", str(pid),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    return (await proc.communicate())[0].decode(errors="replace").strip()


async def _started_this_hub(pid: int) -> bool:
    current = os.getpid()
    while current > 1:
        if current == pid:
            return True
        parent = await _ps(current, "ppid")
        current = int(parent) if parent.isdigit() else 0
    return False


async def close_terminal_session(session_id: str, list_sessions=None) -> None:
    """Ask an idle terminal session to exit, and wait until it has.

    Never forces it: a session that doesn't exit is left alone.
    """
    list_sessions = list_sessions or list_terminal_sessions
    row = next((r for r in await list_sessions() if r["id"] == session_id), None)
    if not row:
        return
    if row["background"]:
        raise CloseError("This is a background session. Stop it with `claude stop` first")
    if row["status"] != "idle":
        raise CloseError("This session is busy or waiting for you. Move it when it is idle")
    pid = row["pid"]
    if not isinstance(pid, int) or pid <= 1 or "claude" not in (await _ps(pid, "command")).lower():
        raise CloseError("Could not identify the session's process. Exit it in its terminal")
    if await _started_this_hub(pid):
        raise CloseError("The hub was started from this session, so closing it would stop the hub")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    for _ in range(40):
        if not await _ps(pid, "pid"):
            return
        await asyncio.sleep(0.25)
    raise CloseError("The session did not exit. Exit it in its terminal, then start it again from there")


async def list_terminal_sessions() -> list[dict]:
    """Every session ``claude agents --json`` reports. Raises RuntimeError on failure:
    an empty board must never mean "could not check"."""
    exe = claude_path()
    if not exe:
        raise RuntimeError("The claude command was not found on PATH")
    proc = await asyncio.create_subprocess_exec(
        exe, "agents", "--json",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 15)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError("Listing sessions timed out") from None
    if proc.returncode:
        raise RuntimeError(f"Listing sessions failed: {err.decode(errors='replace')[:300]}")
    try:
        rows = json.loads(out)
    except ValueError:
        raise RuntimeError("Could not read the session list from claude") from None
    return [
        {
            "id": r["sessionId"],
            "name": r.get("name") or "Untitled session",
            "cwd": r.get("cwd") or "",
            # Any state we don't know is one where the session is not simply running.
            "status": _STATUS.get(r.get("status"), "needs_you" if r.get("status") else "idle"),
            "kind": "terminal",
            "background": r.get("kind") == "background",
            "pid": r.get("pid"),
            "started_at": r.get("startedAt"),
        }
        for r in rows if r.get("sessionId")
    ]
