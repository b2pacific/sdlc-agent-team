"""Find the Claude Code sessions running outside the hub."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil

logger = logging.getLogger(__name__)
_STATUS = {"busy": "working", "idle": "idle"}


def claude_path() -> str | None:
    return shutil.which("claude")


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
            "kind": r.get("kind") or "interactive",
            "started_at": r.get("startedAt"),
        }
        for r in rows if r.get("sessionId")
    ]
