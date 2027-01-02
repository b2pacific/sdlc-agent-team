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
    HookMatcher, PermissionResultAllow, PermissionResultDeny, ResultMessage, delete_session,
)
from claude_agent_sdk.types import PermissionRuleValue, PermissionUpdate

from hub import checker, transcripts
from hub.auth import write_private
from hub.gitrepo import fingerprint, head
from hub.guard import before_bash, before_merge_tool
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
    role: str = "worker"             # worker | central | checker
    base: str = ""                   # the commit its work started from
    parent: str = ""                 # checker only: the session it checks
    before: str = ""                 # checker only: the project's state when it began
    mode: str = "default"           # worker only: one of MODES
    model: str = ""                  # worker only: one of MODELS
    default_mode: str = "auto"       # central only: for sessions it starts and ones moved here
    check: dict | None = None        # the latest check: {status, session, state}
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
    commands: list[dict] = field(default_factory=list)     # the slash commands it knows

    def public(self) -> dict:
        return {
            "id": self.id, "name": self.name, "cwd": self.cwd, "kind": "hub", "role": self.role,
            "check": self.check and {k: self.check[k] for k in ("status", "session")},
            "mode": self.mode, "model": self.model, "default_mode": self.default_mode, "queued": self.queued, "auto_updates": self.auto_updates,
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


# The permission modes the user can choose. Never bypassPermissions: the page is the approval.
MODES = ("default", "acceptEdits", "auto", "plan")
MODELS = ("", "fable", "opus", "sonnet", "haiku")     # "" is the user's default
# These start another session inside this one, which the board would lose track of.
_REPLACES_SESSION = ("/clear", "/reset", "/new")


class SessionManager:
    def __init__(self, store: Path, on_change: Callable[[], None],
                 is_open_elsewhere: Callable[[str], Awaitable[bool]],
                 client_factory=ClaudeSDKClient, readable: Path | None = None):
        self._readable = [str(readable)] if readable else []    # the attached files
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
            session = self.sessions[row["id"]] = Session(**row)
            # The file could have been edited. It must not grant a mode the page doesn't offer.
            session.mode = session.mode if session.mode in MODES else "default"
            session.default_mode = session.default_mode if session.default_mode in MODES else "default"
            if session.check and session.check["status"] == "running":
                session.check["status"] = "failed"      # the hub stopped during it

    def save(self) -> None:
        keys = ("id", "name", "cwd", "created_at", "started", "role", "auto_updates",
                "base", "parent", "before", "mode", "model", "default_mode", "check")
        write_private(self._store, json.dumps(
            [{k: getattr(s, k) for k in keys} for s in self.sessions.values()], indent=1))

    @property
    def default_mode(self) -> str:
        """What the user last chose for a new session."""
        return next((s.default_mode for s in self.sessions.values() if s.role == "central"), "default")

    @default_mode.setter
    def default_mode(self, mode: str) -> None:
        for s in self.sessions.values():
            if s.role == "central":
                s.default_mode = mode

    def get(self, session_id: str) -> Session:
        if session_id not in self.sessions:
            raise HubError("That session is not controlled by the hub")
        return self.sessions[session_id]

    # -- actions ----------------------------------------------------------

    async def create(self, cwd: str, prompt: str, name: str = "", mode: str = "",
                     model: str = "") -> Session:
        path = os.path.realpath(os.path.expanduser(cwd.strip()))
        if not cwd.strip() or not os.path.isdir(path):
            raise HubError(f"Folder not found: {cwd}")
        if not prompt.strip():
            raise HubError("Write what the session should do")
        mode = mode or self.default_mode
        if mode not in MODES or model not in MODELS:
            raise HubError("Unknown permission mode or model")
        title = name.strip() or prompt.strip().splitlines()[0][:60]
        session = Session(id=str(uuid.uuid4()), name=title, cwd=path, created_at=time.time(), mode=mode, model=model,
                          base=await asyncio.to_thread(head, path))
        self.sessions[session.id] = session
        self.save()
        await self.send(session.id, prompt)
        return session

    async def start_check(self, session_id: str) -> Session:
        """Have a separate session check this one's work."""
        target = self.get(session_id)
        if target.role != "worker":
            raise HubError("Only a working session can be checked")
        if target.status not in ("idle", "stopped") or target.pending:
            raise HubError("Wait until the session is idle")
        if target.check and target.check["status"] == "running":
            raise HubError("A check is already running")
        request = await asyncio.to_thread(checker.request_of, target.id)
        state = await asyncio.to_thread(fingerprint, target.cwd)
        if not request or not state:
            raise HubError("There is nothing to check: it needs a request and a git repository with a commit")
        check = Session(id=str(uuid.uuid4()), name=f"Check: {target.name}", cwd=target.cwd,
                        created_at=time.time(), role="checker", parent=target.id, before=state)
        self.sessions[check.id] = check
        if target.check:
            self.sessions.pop(target.check["session"], None)    # only the latest check is kept
        target.check = {"status": "running", "session": check.id, "state": state}
        self.save()
        try:
            await self.send(check.id, checker.prompt(request, target.base))
        except HubError:
            target.check = {**target.check, "status": "failed"}
            raise
        finally:
            self.save()
            self.on_change()
        return check

    async def _finish_check(self, check: Session, report: str, failed: bool) -> None:
        target = self.sessions.get(check.parent)
        if not target or not target.check or target.check["session"] != check.id \
                or target.check["status"] != "running":
            return
        if failed:
            status = "failed"
        elif await asyncio.to_thread(fingerprint, check.cwd) != check.before:
            status = "void"     # the project changed during the check, by whoever
        else:
            status = checker.verdict(report)
        target.check = {**target.check, "status": status, "report": report[:20_000]}
        self.save()

    async def send_findings(self, session_id: str) -> None:
        """Give the check's report to the session that did the work."""
        target = self.get(session_id)
        if not target.check or target.check["status"] != "problems":
            raise HubError("There are no findings to send")
        await self.send(session_id, "[Hub check] An independent check of your work reported the problems below. "
                        "Reproduce each one first. Fix the real ones and add a test for each; if one is wrong, say why "
                        "instead of changing the code.\n\n" + target.check["report"])
        target.check = {**target.check, "status": "sent"}
        self.save()
        self.on_change()

    def adopt(self, session_id: str, name: str, cwd: str) -> None:
        """Take over a session that was closed in its terminal. It resumes on the next message."""
        session = self.sessions.get(session_id)
        if session:
            session.name, session.cwd, session.status, session.error = name, cwd, "stopped", ""
        else:
            self.sessions[session_id] = Session(
                id=session_id, name=name, cwd=cwd, created_at=time.time(), started=True,
                mode=self.default_mode)
        self.save()
        self.on_change()

    async def send(self, session_id: str, text: str) -> None:
        session = self.get(session_id)
        if not text.strip():
            raise HubError("The message is empty")
        if text.split()[0] in _REPLACES_SESSION:
            raise HubError("To start with an empty conversation, use New session")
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
        await self.end(self.get(session_id))

    async def end(self, session: Session) -> None:
        if session.task and not session.task.done():
            session.task.cancel()
            await asyncio.gather(session.task, return_exceptions=True)
        session.status = "stopped"
        self.on_change()

    async def set_mode(self, session_id: str, mode: str) -> None:
        """Change what a session may do without asking. Only the page calls this."""
        session = self.get(session_id)
        if session.role != "worker" or mode not in MODES:
            raise HubError("That permission mode can't be used here")
        async with session.lock:
            if session.client:
                try:
                    await session.client.set_permission_mode(mode)
                except Exception as e:
                    raise HubError(f"Claude Code did not accept the mode: {e}") from e
            session.mode = mode
        self.save()
        self.on_change()

    async def set_model(self, session_id: str, model: str) -> None:
        session = self.get(session_id)
        if session.role != "worker" or model not in MODELS:
            raise HubError("That model can't be used here")
        async with session.lock:
            if session.client:
                try:
                    await session.client.set_model(model or None)
                except Exception as e:
                    raise HubError(f"Claude Code did not accept the model: {e}") from e
            session.model = model
        self.save()
        self.on_change()

    async def close(self, session_id: str, delete: bool = False) -> None:
        """Stop a session and take it off the board, with its checks. ``delete`` also deletes
        Claude Code's saved conversation, for good."""
        session = self.get(session_id)
        if session.role == "central":
            raise HubError("The central Claude can't be closed")
        if delete and await self._is_open_elsewhere(session_id):
            raise HubError("This session is open in a terminal. Close it there first.")
        gone = [session_id, *(s.id for s in self.sessions.values() if s.parent == session_id)]
        for i in gone:
            await self.stop(i)
        self.remove(session_id)
        if delete:
            for i in gone:
                await self.delete_conversation(i)

    async def delete_conversation(self, session_id: str) -> None:
        if session_id in self.sessions or await self._is_open_elsewhere(session_id):
            raise HubError("Close the session first")
        if await asyncio.to_thread(transcripts.find, session_id):
            try:
                await asyncio.to_thread(delete_session, session_id)
            except (OSError, ValueError) as e:
                raise HubError(f"Could not delete the conversation: {e}") from e

    def remove(self, session_id: str) -> None:
        """Take a stopped session and its checks off the board. Claude Code keeps the conversation."""
        session = self.get(session_id)
        gone = [session, *(s for s in self.sessions.values() if s.parent == session_id)]
        if session.role == "central" or any(s.task and not s.task.done() for s in gone):
            raise HubError("Stop the session first")
        for s in gone:
            del self.sessions[s.id]
        self.save()
        self.on_change()

    async def shutdown(self) -> None:
        await asyncio.gather(*(self.stop(i) for i in list(self.sessions)), return_exceptions=True)

    def answer(self, session_id: str, request_id: str, decision: str,
               answers: dict | None = None, message: str = "", mode: str = "") -> None:
        """Resolve a permission request or a question, and with ``mode`` also change what is asked
        from now on. Only the page calls this."""
        session = self.get(session_id)
        request = session.pending.get(request_id)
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
            if mode and (mode not in MODES or session.role != "worker"):
                raise HubError("That permission mode can't be used here")
            if request["tool"] == "ExitPlanMode":       # planning is over, so something else must apply
                mode = mode or "default"
            change = [PermissionUpdate(type="setMode", mode=mode, destination="session")] if mode else None
            result = PermissionResultAllow(updated_input=request["_input"], updated_permissions=change)
            if mode:
                session.mode = mode
                self.save()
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
        elif session.role == "checker":
            specific = checker.options()
        else:
            specific = {
                "system_prompt": {"type": "preset", "preset": "claude_code"},
                "setting_sources": ["user", "project", "local"],
                "hooks": {"PreToolUse": [HookMatcher(matcher="Bash|Monitor", hooks=[before_bash], timeout=120),
                                         HookMatcher(matcher="mcp__.*merge_pull_request.*", hooks=[before_merge_tool])]},
                "model": session.model or None,
            }
        options = ClaudeAgentOptions(
            cwd=session.cwd,
            cli_path=claude_path(),   # the user's version, not the one bundled with the SDK
            permission_mode=session.mode,
            can_use_tool=self._permission_callback(session),
            stderr=lambda line: logger.debug("%s: %s", session.id, line),
            add_dirs=[] if session.role == "central" else self._readable,
            **identity, **specific,
        )
        try:
            async with self._client_factory(options) as client:
                session.client = client
                session.commands = [
                    {k: c.get(k) or "" for k in ("name", "description", "argumentHint")}
                    for c in (await client.get_server_info() or {}).get("commands") or []
                    if "/" + c.get("name", "") not in _REPLACES_SESSION]
                session.ready.set()
                async for message in client.receive_messages():
                    if isinstance(message, AssistantMessage):
                        status = "working"
                    elif isinstance(message, ResultMessage):
                        status = "idle"
                        session.error = (message.result or message.subtype or "") if message.is_error else ""
                        if session.role == "checker":
                            await self._finish_check(session, message.result or "", message.is_error)
                            break       # one report, then its process can go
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
            if session.role == "checker":
                await self._finish_check(session, "", failed=True)     # only if it has no result yet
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
