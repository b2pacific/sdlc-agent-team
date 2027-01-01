"""Run Claude Code sessions that the hub controls.

Each session is one long-lived Agent SDK client owned by one asyncio task.
Claude Code decides what needs permission, from the user's own settings; what it
asks about waits here until the user answers on the page. Nothing else answers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from claude_agent_sdk import (
    AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient,
    PermissionResultAllow, PermissionResultDeny, ResultMessage,
)
from claude_agent_sdk.types import PermissionRuleValue, PermissionUpdate

from hub.terminals import claude_path

logger = logging.getLogger(__name__)
START_TIMEOUT_SEC = 60


class HubError(Exception):
    """A request the hub refuses, with a message for the user."""


@dataclass
class Session:
    id: str
    name: str
    cwd: str
    created_at: float
    role: str = "worker"             # worker | central
    auto_updates: bool = True        # central only
    started: bool = False            # has a transcript, so it can be resumed
    status: str = "stopped"          # starting | working | idle | error | stopped
    error: str = ""
    client: ClaudeSDKClient | None = None
    task: asyncio.Task | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: dict[str, dict] = field(default_factory=dict)
    queued: list[str] = field(default_factory=list)

    def public(self) -> dict:
        return {
            "id": self.id, "name": self.name, "cwd": self.cwd, "kind": "hub", "role": self.role,
            "queued": self.queued, "auto_updates": self.auto_updates,
            "status": "needs_you" if self.pending else self.status,
            "error": self.error, "started_at": int(self.created_at * 1000),
            "pending": [{k: v for k, v in p.items() if not k.startswith("_")}
                        for p in self.pending.values()],
        }


def _session_rules(suggestions: list) -> list[PermissionUpdate]:
    """Claude Code's "always allow" suggestions, limited to this session so that
    nothing is written to the user's settings. The SDK passes them as plain dicts."""
    updates = []
    for s in suggestions:
        if not isinstance(s, dict) or s.get("type") != "addRules" or s.get("behavior") != "allow":
            continue
        rules = [PermissionRuleValue(r["toolName"], r.get("ruleContent")) for r in s.get("rules") or []]
        if rules:
            updates.append(PermissionUpdate(type="addRules", rules=rules, behavior="allow", destination="session"))
    return updates


class SessionManager:
    def __init__(self, store: Path, on_change: Callable[[], None],
                 is_open_elsewhere: Callable[[str], Awaitable[bool]],
                 client_factory=ClaudeSDKClient):
        self._store = store
        self.on_change = on_change
        self.central_options: Callable[[], dict] | None = None
        self.on_turn_end: Callable[[Session], None] = lambda session: None
        self._is_open_elsewhere = is_open_elsewhere
        self._client_factory = client_factory
        self.sessions: dict[str, Session] = {}
        self._load()

    # -- storage ----------------------------------------------------------

    def _load(self) -> None:
        if not self._store.exists():
            return
        for row in json.loads(self._store.read_text()):
            self.sessions[row["id"]] = Session(**row)

    def save(self) -> None:
        self._store.parent.mkdir(parents=True, exist_ok=True)
        keys = ("id", "name", "cwd", "created_at", "started", "role", "auto_updates")
        tmp = self._store.with_suffix(".tmp")
        tmp.write_text(json.dumps([{k: getattr(s, k) for k in keys} for s in self.sessions.values()], indent=1))
        tmp.replace(self._store)

    def get(self, session_id: str) -> Session:
        if session_id not in self.sessions:
            raise HubError("That session is not controlled by the hub")
        return self.sessions[session_id]

    # -- actions ----------------------------------------------------------

    async def create(self, cwd: str, prompt: str, name: str = "") -> Session:
        path = os.path.realpath(os.path.expanduser(cwd.strip()))
        if not cwd.strip() or not os.path.isdir(path):
            raise HubError(f"Folder not found: {cwd}")
        if not prompt.strip():
            raise HubError("Write what the session should do")
        title = name.strip() or prompt.strip().splitlines()[0][:60]
        session = Session(id=str(uuid.uuid4()), name=title, cwd=path, created_at=time.time())
        self.sessions[session.id] = session
        self.save()
        await self.send(session.id, prompt)
        return session

    def adopt(self, session_id: str, name: str, cwd: str) -> None:
        """Take over a session that was closed in its terminal. It resumes on the next message."""
        session = self.sessions.get(session_id)
        if session:
            session.name, session.cwd, session.status, session.error = name, cwd, "stopped", ""
        else:
            self.sessions[session_id] = Session(
                id=session_id, name=name, cwd=cwd, created_at=time.time(), started=True)
        self.save()
        self.on_change()

    async def send(self, session_id: str, text: str) -> None:
        session = self.get(session_id)
        if not text.strip():
            raise HubError("The message is empty")
        async with session.lock:  # two quick messages must not start two processes
            if session.task is None or session.task.done():
                await self._start(session)
            session.status = "working"
            try:
                await session.client.query(text)
            except Exception as e:
                session.status, session.error = "error", str(e)
                raise HubError(f"Could not send the message: {e}") from e
            finally:
                self.on_change()
            if not session.started:
                session.started = True
                self.save()

    async def interrupt(self, session_id: str) -> None:
        session = self.get(session_id)
        if session.client and session.status == "working":
            await session.client.interrupt()

    async def stop(self, session_id: str) -> None:
        """End the process. The conversation is kept and resumes on the next message."""
        session = self.get(session_id)
        if session.task and not session.task.done():
            session.task.cancel()
            await asyncio.gather(session.task, return_exceptions=True)
        session.status = "stopped"
        self.on_change()

    async def shutdown(self) -> None:
        await asyncio.gather(*(self.stop(i) for i in list(self.sessions)), return_exceptions=True)

    def answer(self, session_id: str, request_id: str, decision: str,
               answers: dict | None = None, message: str = "") -> None:
        """Resolve a permission request or a question. Only the page calls this."""
        request = self.get(session_id).pending.get(request_id)
        if not request or request["_future"].done():
            raise HubError("That request was already answered or withdrawn")
        if decision == "deny":
            result = PermissionResultDeny(message=message.strip() or "The user declined this.")
        elif request["type"] == "question":
            missing = [q["question"] for q in request["questions"] if not (answers or {}).get(q["question"])]
            if decision != "allow" or missing:
                raise HubError("Answer every question first")
            result = PermissionResultAllow(updated_input={**request["_input"], "answers": answers})
        elif decision == "allow":
            result = PermissionResultAllow(updated_input=request["_input"])
        elif decision == "allow_session" and request["_rules"]:
            result = PermissionResultAllow(updated_input=request["_input"], updated_permissions=request["_rules"])
        else:
            raise HubError("Unknown decision")
        request["_future"].set_result(result)

    # -- running ----------------------------------------------------------

    async def _start(self, session: Session) -> None:
        if session.started and await self._is_open_elsewhere(session.id):
            raise HubError("This session is open in a terminal. Close it there first.")
        session.ready = asyncio.Event()
        session.status, session.error = "starting", ""
        session.task = asyncio.create_task(self._run(session), name=f"hub-{session.id}")
        self.on_change()
        waiter = asyncio.create_task(session.ready.wait())
        try:
            await asyncio.wait({waiter, session.task}, timeout=START_TIMEOUT_SEC,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
        if not session.ready.is_set():
            session.task.cancel()
            await asyncio.gather(session.task, return_exceptions=True)
            session.status = "error"
            session.error = session.error or "Claude Code did not start in time"
            self.on_change()
            raise HubError(f"Could not start the session: {session.error}")

    async def _run(self, session: Session) -> None:
        identity = {"resume": session.id} if session.started else {"session_id": session.id}
        if session.role == "central":
            specific = self.central_options()
        else:
            specific = {
                "system_prompt": {"type": "preset", "preset": "claude_code"},
                "setting_sources": ["user", "project", "local"],
            }
        options = ClaudeAgentOptions(
            cwd=session.cwd,
            cli_path=claude_path(),   # the user's version, not the one bundled with the SDK
            permission_mode="default",
            can_use_tool=self._permission_callback(session),
            stderr=lambda line: logger.debug("%s: %s", session.id, line),
            **identity, **specific,
        )
        try:
            async with self._client_factory(options) as client:
                session.client = client
                session.ready.set()
                async for message in client.receive_messages():
                    if isinstance(message, AssistantMessage):
                        status = "working"
                    elif isinstance(message, ResultMessage):
                        status = "idle"
                        session.error = (message.result or message.subtype or "") if message.is_error else ""
                    else:
                        continue
                    session.status = status
                    if status == "idle":
                        self.on_turn_end(session)
                    self.on_change()
            session.status = "stopped"
        except asyncio.CancelledError:
            session.status = "stopped"
            raise
        except Exception as e:
            logger.exception("Session %s ended with an error", session.id)
            session.status, session.error = "error", str(e)
        finally:
            session.client = None
            session.pending.clear()
            self.on_turn_end(session)
            self.on_change()

    def _permission_callback(self, session: Session):
        async def can_use_tool(tool: str, tool_input: dict, context):
            request_id = uuid.uuid4().hex
            request = {
                "id": request_id, "tool": tool, "at": int(time.time() * 1000),
                "_input": tool_input, "_rules": [],
                "_future": asyncio.get_running_loop().create_future(),
            }
            if tool == "AskUserQuestion":
                request.update(type="question", questions=tool_input.get("questions") or [])
            else:
                rules = _session_rules(context.suggestions or [])
                request.update(
                    type="permission", input=tool_input, _rules=rules,
                    session_rules=[f"{r.tool_name}({r.rule_content})" if r.rule_content else r.tool_name
                                   for u in rules for r in u.rules],
                )
            session.pending[request_id] = request
            self.on_change()
            try:
                return await request["_future"]
            finally:  # also when Claude Code withdraws the request
                session.pending.pop(request_id, None)
                self.on_change()

        return can_use_tool
