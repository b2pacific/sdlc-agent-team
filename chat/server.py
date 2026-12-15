from __future__ import annotations
"""
FastAPI + WebSocket chat server.

Endpoints:
  POST /chat                        — send a message, get a response (or task_id)
  GET  /tasks/{task_id}/status      — current status + stage progress
  POST /tasks/{task_id}/approve     — approve/reject a pending approval
  GET  /conversations               — list conversation sessions
  GET  /conversations/{session_id}  — message history for a session
  WS   /ws                          — bidirectional real-time channel
"""
import asyncio
import json
import logging
import os
import secrets
import threading
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, Query, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from config import CHAT_SECRET, DB_PATH, OUTPUTS_DIR
from db.schema import initialize_db
from db.manager import DatabaseManager
from agents.chat.agent import ChatAgent

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def _require_auth(authorization: str = Header(default="")) -> None:
    """Enforce Bearer token auth on HTTP routes when CHAT_SECRET is set."""
    if not CHAT_SECRET:
        return  # auth disabled — safe for local use
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(token, CHAT_SECRET):
        raise HTTPException(status_code=401, detail="Unauthorized")


_LOCAL_HOSTNAMES = ("localhost", "127.0.0.1", "::1")


def _request_allowed(headers) -> bool:
    """Block other websites from driving this server through your browser.

    - A browser always sends Origin on WebSocket and cross-site requests; it
      must name this server. Browsers do not apply CORS to WebSockets, so
      without this any page you visit could open ws://localhost:<port>/ws.
    - Without CHAT_SECRET the server must be reached as localhost. This stops
      DNS rebinding (evil.example resolving to 127.0.0.1, which makes Origin
      and Host match) and LAN access to an open, password-less server.
    Non-browser clients that send no Origin are still allowed.
    """
    host = headers.get("host", "")
    origin = headers.get("origin")
    if origin and urlparse(origin).netloc != host:
        return False
    if CHAT_SECRET:
        return True
    hostname = urlparse(f"//{host}").hostname or ""
    return hostname in _LOCAL_HOSTNAMES


# ---------------------------------------------------------------------------
# WebSocket connection manager
# ---------------------------------------------------------------------------

class ConnectionManager:
    def __init__(self):
        self._active: list[WebSocket] = []
        self._lock = threading.Lock()

    def add(self, ws: WebSocket):
        with self._lock:
            self._active.append(ws)

    def remove(self, ws: WebSocket):
        with self._lock:
            self._active = [w for w in self._active if w is not ws]

    def has_connections(self) -> bool:
        with self._lock:
            return len(self._active) > 0

    async def broadcast(self, data: dict):
        message = json.dumps(data)
        dead = []
        with self._lock:
            targets = list(self._active)
        for ws in targets:
            try:
                await ws.send_text(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.remove(ws)


ws_manager = ConnectionManager()

# Event loop reference — captured at startup so background threads can schedule
# coroutines onto the correct uvicorn loop via asyncio.run_coroutine_threadsafe().
_event_loop = None

# Single DatabaseManager instance for the chat server. Initialised in lifespan
# so that all requests and WebSocket connections share one connection pool,
# rather than each request creating a fresh pool of connections.
_db: Optional[DatabaseManager] = None

# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _event_loop, _db
    _event_loop = asyncio.get_running_loop()
    initialize_db(DB_PATH)
    _db = DatabaseManager(DB_PATH)
    yield


app = FastAPI(title="AI Agents Chat", lifespan=lifespan)


@app.middleware("http")
async def _block_foreign_requests(request, call_next):
    if not _request_allowed(request.headers):
        return JSONResponse({"detail": "Forbidden origin or host"}, status_code=403)
    return await call_next(request)

# Static files (frontend)
_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


def _get_db() -> DatabaseManager:
    assert _db is not None, "DatabaseManager not initialised — lifespan not run"
    return _db


def _get_chat_agent(db: DatabaseManager) -> ChatAgent:
    return ChatAgent(db)


# ---------------------------------------------------------------------------
# Request/Response models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str
    session_id: str = "default"


class ApprovalRequest(BaseModel):
    approved: bool
    approval_id: int


class ClarificationResponse(BaseModel):
    clarification_id: int
    answer: str


class TaskMessageRequest(BaseModel):
    message: str
    session_id: str = "default"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
async def index():
    # The HTML page is public — auth is enforced by the WebSocket handshake
    # and by Bearer token checks on the JSON API routes.
    index_path = os.path.join(_static_dir, "index.html")
    if os.path.exists(index_path):
        return FileResponse(
            index_path,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse({"status": "AI Agents Chat API running"})


@app.post("/chat")
async def chat(req: ChatRequest, _: None = Depends(_require_auth)):
    db = _get_db()
    agent = _get_chat_agent(db)
    result = await asyncio.to_thread(agent.handle_message, req.message, session_id=req.session_id)

    # Notify WebSocket clients about any created tasks
    for task_id in result.get("tasks_created", []):
        await ws_manager.broadcast({
            "type": "task_created",
            "task_id": task_id,
            "status": "pending",
        })

    return {
        "response": result["response"],
        "tasks_created": result.get("tasks_created", []),
        "session_id": req.session_id,
    }


@app.get("/tasks/{task_id}/status")
async def get_task_status(task_id: str, _: None = Depends(_require_auth)):
    db = _get_db()
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {
        "task_id": task_id,
        "status": task["status"],
        "retry_count": task.get("retry_count", 0),
        "debug_count": task.get("debug_count", 0),
    }


def _pending_approval(db: DatabaseManager, approval_id, task_id: Optional[str]) -> dict:
    """Return the approval row if it exists, is pending and (when given) belongs
    to *task_id*. Raises LookupError / ValueError otherwise. Shared by the HTTP
    routes and the WebSocket so both apply the same checks."""
    try:
        approval_id = int(approval_id)
    except (TypeError, ValueError):
        raise ValueError("approval id must be an integer")
    approval = db.get_approval(approval_id)
    if not approval:
        raise LookupError("Approval not found")
    if task_id is not None and approval["task_id"] != task_id:
        raise ValueError("Approval task_id mismatch")
    if approval["status"] != "pending":
        raise ValueError("Approval already resolved")
    return approval


def _resolve_approval(db: DatabaseManager, approval_id, approved: bool,
                      task_id: Optional[str] = None) -> str:
    approval = _pending_approval(db, approval_id, task_id)
    from utils.approval_gate import resolve_approval
    new_status = "approved" if approved is True else "rejected"
    db.update_approval_status(approval["id"], new_status)
    resolve_approval(approval["id"], approved is True)
    return new_status


def _answer_clarification(db: DatabaseManager, clarification_id, answer: str,
                          task_id: Optional[str] = None) -> bool:
    """Record the answer, unblock a waiting thread, re-queue an escalated task.
    Returns whether the task was resumed."""
    approval = _pending_approval(db, clarification_id, task_id)
    from utils.clarification_gate import resolve_clarification
    from utils.escalation import resume_escalated_task
    db.update_approval_status(approval["id"], "answered")
    db.save_clarification_answer(approval["id"], answer)
    resolve_clarification(approval["id"], answer)
    if not approval.get("task_id"):
        return False
    return resume_escalated_task(approval["task_id"], answer, db)


def _http_error(e: Exception) -> HTTPException:
    return HTTPException(status_code=404 if isinstance(e, LookupError) else 400,
                         detail=str(e))


@app.post("/tasks/{task_id}/approve")
async def approve_task(task_id: str, req: ApprovalRequest, _: None = Depends(_require_auth)):
    try:
        new_status = _resolve_approval(_get_db(), req.approval_id, req.approved, task_id)
    except (LookupError, ValueError) as e:
        raise _http_error(e)
    return {"approval_id": req.approval_id, "status": new_status}


@app.get("/conversations")
async def list_conversations(_: None = Depends(_require_auth)):
    db = _get_db()
    sessions = db.list_sessions()
    return {"sessions": sessions}


@app.get("/conversations/{session_id}")
async def get_conversation(session_id: str, limit: int = 50, _: None = Depends(_require_auth)):
    db = _get_db()
    history = db.get_conversation_history(session_id, limit=limit)
    return {"session_id": session_id, "messages": history}


@app.get("/approvals/pending")
async def pending_approvals(_: None = Depends(_require_auth)):
    db = _get_db()
    approvals = db.get_pending_approvals()
    return {"approvals": approvals}


@app.post("/tasks/{task_id}/clarify")
async def clarify_task(task_id: str, req: ClarificationResponse, _: None = Depends(_require_auth)):
    try:
        resumed = _answer_clarification(_get_db(), req.clarification_id, req.answer, task_id)
    except (LookupError, ValueError) as e:
        raise _http_error(e)
    return {"clarification_id": req.clarification_id, "status": "answered",
            "resumed": resumed}


@app.post("/tasks/{task_id}/message")
async def task_message(task_id: str, req: TaskMessageRequest,
                       _: None = Depends(_require_auth)):
    """Post a message into a task's chat thread.

    Routes through the chat agent so it can classify intent (query / steer /
    add-context / cancel) and act on the named task. Mirrors the WebSocket
    `task_message` flow but as a JSON endpoint for non-WS clients.
    """
    db = _get_db()
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    agent = _get_chat_agent(db)
    result = await asyncio.to_thread(
        agent.handle_message, req.message, session_id=req.session_id, task_id=task_id,
    )
    return {
        "task_id": task_id,
        "response": result.get("response", ""),
        "tasks_created": result.get("tasks_created", []),
    }


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: str = Query(default="")):
    if not _request_allowed(websocket.headers):
        await websocket.close(code=4403)
        return
    if CHAT_SECRET and not secrets.compare_digest(token, CHAT_SECRET):
        # Accept first: closing during the handshake reaches the browser as a
        # plain 1006, so the page could never tell "password needed" apart.
        await websocket.accept()
        await websocket.close(code=4401)
        return
    await websocket.accept()
    ws_manager.add(websocket)
    db = _get_db()
    agent = _get_chat_agent(db)

    # Always send a connected acknowledgment first so the client can
    # authenticate (hide login overlay) regardless of pending approvals.
    await websocket.send_text(json.dumps({"type": "connected"}))

    # Send pending approvals on connect
    pending = db.get_pending_approvals()
    if pending:
        await websocket.send_text(json.dumps({
            "type": "pending_approvals",
            "approvals": pending,
        }))

    # Send pending clarifications on connect
    pending_clarifications = db.get_pending_clarifications()
    if pending_clarifications:
        await websocket.send_text(json.dumps({
            "type": "pending_clarifications",
            "clarifications": pending_clarifications,
        }))

    # Send pending task-inbox messages on connect so per-task threads
    # in the UI re-hydrate after a refresh. Groups by task_id.
    inbox_by_task: dict[str, list] = {}
    # Cheap: only rehydrate for non-terminal tasks (running, pending).
    _ACTIVE_STATUSES = (
        "pending", "spec_generation", "planning", "building", "reviewing",
        "designing_tests", "qa_running", "debugging", "researching",
        "briefing", "knowledge_ingesting", "knowledge_querying",
    )
    for status in _ACTIVE_STATUSES:
        for t in db.get_tasks_by_status(status):
            pending_msgs = db.list_pending_inbox(t["task_id"])
            if pending_msgs:
                inbox_by_task[t["task_id"]] = pending_msgs
    if inbox_by_task:
        await websocket.send_text(json.dumps({
            "type": "pending_task_inbox",
            "by_task": inbox_by_task,
        }))

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_text(json.dumps({"type": "error", "detail": "Invalid JSON"}))
                continue

            msg_type = data.get("type", "chat")

            if msg_type == "chat":
                message = data.get("message", "")
                session_id = data.get("session_id", "default")
                result = await asyncio.to_thread(agent.handle_message, message, session_id=session_id)

                # Notify about created tasks
                for task_id in result.get("tasks_created", []):
                    await ws_manager.broadcast({
                        "type": "task_created",
                        "task_id": task_id,
                        "status": "pending",
                    })

                await websocket.send_text(json.dumps({
                    "type": "chat_response",
                    "response": result["response"],
                    "tasks_created": result.get("tasks_created", []),
                    "session_id": session_id,
                }))

            elif msg_type == "approve":
                approval_id = data.get("approval_id")
                if approval_id is not None:
                    try:
                        new_status = _resolve_approval(
                            db, approval_id, data.get("approved", False) is True,
                        )
                    except (LookupError, ValueError) as e:
                        await websocket.send_text(json.dumps({"type": "error", "detail": str(e)}))
                        continue
                    await websocket.send_text(json.dumps({
                        "type": "approval_resolved",
                        "approval_id": approval_id,
                        "status": new_status,
                    }))

            elif msg_type == "clarify":
                clarification_id = data.get("clarification_id")
                answer = data.get("answer", "")
                if clarification_id is not None:
                    try:
                        resumed = _answer_clarification(db, clarification_id, answer)
                    except (LookupError, ValueError) as e:
                        await websocket.send_text(json.dumps({"type": "error", "detail": str(e)}))
                        continue
                    await websocket.send_text(json.dumps({
                        "type": "clarification_resolved",
                        "clarification_id": clarification_id,
                        "resumed": resumed,
                    }))

            elif msg_type == "task_message":
                # Per-task thread message: route through chat agent with
                # task_id set so it classifies intent (query/steer/context/cancel)
                # and acts on the named task instead of creating a new one.
                t_task_id = data.get("task_id", "")
                message = data.get("message", "")
                session_id = data.get("session_id", "default")
                if not t_task_id or not message:
                    await websocket.send_text(json.dumps({
                        "type": "error",
                        "detail": "task_message requires task_id and message",
                    }))
                    continue
                task = db.get_task(t_task_id)
                if not task:
                    await websocket.send_text(json.dumps({
                        "type": "error",
                        "detail": f"Task {t_task_id} not found",
                    }))
                    continue
                # Reply to this socket only; steering broadcasts are emitted
                # separately by the chat agent's notify_steering_queued helper.
                result = await asyncio.to_thread(
                    agent.handle_message, message, session_id=session_id, task_id=t_task_id,
                )
                await websocket.send_text(json.dumps({
                    "type": "task_message_response",
                    "task_id": t_task_id,
                    "response": result.get("response", ""),
                    "tasks_created": result.get("tasks_created", []),
                    "session_id": session_id,
                }))

    except WebSocketDisconnect:
        ws_manager.remove(websocket)
    except Exception as e:
        logger.error(f"WebSocket error: {e}", exc_info=True)
        ws_manager.remove(websocket)


# ---------------------------------------------------------------------------
# Utility: push notification to WebSocket clients (called from pipeline threads)
# ---------------------------------------------------------------------------

def _push(data: dict) -> None:
    """Broadcast *data* to every WebSocket client. Safe to call from any
    thread (pipeline workers, orchestrator); a no-op before the server starts."""
    try:
        if _event_loop and _event_loop.is_running():
            asyncio.run_coroutine_threadsafe(ws_manager.broadcast(data), _event_loop)
    except Exception as e:
        logger.debug(f"WebSocket push of {data.get('type')} failed: {e}")


def notify_task_update(task_id: str, status: str, extra: dict = None):
    _push({"type": "task_update", "task_id": task_id, "status": status, **(extra or {})})


def notify_approval_request(approval_id: int, task_id: str, agent: str,
                             action_type: str, description: str, payload: dict = None):
    _push({"type": "approval_request", "approval_id": approval_id, "task_id": task_id,
           "agent": agent, "action_type": action_type, "description": description,
           "payload": payload or {}})


def notify_clarification_request(clarification_id: int, task_id: str, agent: str,
                                  question: str, choices: list = None):
    _push({"type": "clarification_request", "clarification_id": clarification_id,
           "task_id": task_id, "agent": agent, "question": question,
           "choices": choices or []})


def notify_monitor_alert(alert_id: str, monitor_name: str, content: str,
                          severity: str = "info", fired_at: str = ""):
    _push({"type": "monitor_alert", "alert_id": alert_id, "monitor_name": monitor_name,
           "content": content, "severity": severity, "fired_at": fired_at})
