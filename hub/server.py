"""HTTP and WebSocket API for the session hub."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from chat.auth import check_secret, host_allowed, origin_allowed
from hub import transcripts
from hub.central import Central
from hub.manager import HubError, SessionManager
from hub.terminals import CloseError, close_terminal_session, list_terminal_sessions

logger = logging.getLogger(__name__)
_ROOT = Path(__file__).resolve().parent
POLL_SEC = 3


class NewSession(BaseModel):
    cwd: str
    prompt: str
    name: str = ""


class Message(BaseModel):
    text: str


class AutoUpdates(BaseModel):
    on: bool


class Answer(BaseModel):
    decision: str
    answers: dict[str, str] | None = None
    message: str = ""


def _require_auth(authorization: str = Header(default="")) -> None:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not check_secret(token):
        raise HTTPException(status_code=401, detail="Unauthorized")


class Board:
    """Combines hub and terminal sessions and pushes changes to open pages."""

    def __init__(self, store: Path, list_terminals=list_terminal_sessions, client_factory=None,
                 close_terminal=close_terminal_session):
        self._close_terminal = close_terminal
        self._moving: set[str] = set()
        self._list_terminals = list_terminals
        self._terminals: list[dict] = []
        self._error = ""
        self._changed = asyncio.Event()
        self._clients: set[WebSocket] = set()
        extra = {"client_factory": client_factory} if client_factory else {}
        self.manager = SessionManager(store, self._changed.set, self._open_elsewhere, **extra)
        self.central = Central(self.manager, store.parent, self._current_rows)

    async def _open_elsewhere(self, session_id: str) -> bool:
        try:
            return any(t["id"] == session_id for t in await self._list_terminals())
        except RuntimeError as e:
            raise HubError(f"Could not check whether it is open in a terminal: {e}") from e

    async def refresh_terminals(self) -> None:
        try:
            self._terminals, self._error = await self._list_terminals(), ""
        except Exception as e:
            # Keep the last known list, and say it is out of date.
            self._error = str(e) or type(e).__name__

    async def move_to_hub(self, session_id: str) -> None:
        """Close a session in its terminal and continue it here. Only the page calls this."""
        await self.refresh_terminals()
        row = next((t for t in self._terminals if t["id"] == session_id), None)
        if self._error or not row:
            raise HubError(self._error or "That session is no longer open in a terminal")
        if session_id in self._moving:
            raise HubError("That session is already being moved")
        self._moving.add(session_id)
        try:
            # Checked first, so nothing is closed that could not be resumed.
            folder = await asyncio.to_thread(transcripts.resume_folder, session_id)
            if not folder:
                raise HubError("Its saved conversation was not found, so it can't be resumed here")
            await self._close_terminal(session_id)
            self.manager.adopt(session_id, row["name"], folder)
            await self.refresh_terminals()
        except CloseError as e:
            raise HubError(str(e)) from e
        except RuntimeError as e:
            raise HubError(f"Could not check the session: {e}") from e
        finally:
            self._moving.discard(session_id)

    async def _current_rows(self) -> list[dict]:
        await self.refresh_terminals()
        if self._error:
            raise RuntimeError(f"The terminal session list is unavailable: {self._error}")
        return (await self.snapshot())["sessions"]

    def _snapshot(self) -> dict:
        hub = {s.id: s.public() for s in self.manager.sessions.values()}
        for t in self._terminals:
            # A stopped hub session that was resumed in a terminal belongs to the terminal.
            if t["id"] in hub and hub[t["id"]]["status"] in ("stopped", "error"):
                del hub[t["id"]]
        rows = list(hub.values()) + [t for t in self._terminals if t["id"] not in hub]
        return {
            "type": "sessions", "error": self._error,
            "sessions": [{"pending": [], "error": "", **r, **transcripts.summary(r["id"])} for r in rows],
        }

    async def snapshot(self) -> dict:
        return await asyncio.to_thread(self._snapshot)

    async def poll(self) -> None:
        while True:
            if self._clients:
                try:
                    await self.refresh_terminals()
                    self.central.observe((await self.snapshot())["sessions"])
                    self._changed.set()
                except Exception:
                    logger.exception("Could not check the sessions")
            await asyncio.sleep(POLL_SEC)

    async def publish(self) -> None:
        last = None
        while True:
            await self._changed.wait()
            self._changed.clear()
            try:
                current = await self.snapshot()
                if current != last:
                    last = current
                    for ws in list(self._clients):
                        try:
                            await ws.send_json(current)
                        except Exception:
                            self._clients.discard(ws)
            except Exception:
                logger.exception("Could not update the board")
            await asyncio.sleep(0.2)  # group bursts of changes

    async def serve(self, ws: WebSocket) -> None:
        await self.refresh_terminals()
        await ws.send_json(await self.snapshot())
        self._clients.add(ws)
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            self._clients.discard(ws)


def create_app(store: Path | None = None, **board_options) -> FastAPI:
    store = store or Path(os.getenv("HUB_STORE", _ROOT.parent / "hub_data" / "sessions.json"))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        board = app.state.board = Board(store, **board_options)
        loops = [asyncio.create_task(board.poll()), asyncio.create_task(board.publish()),
                 asyncio.create_task(board.central.run())]
        yield
        for task in loops:
            task.cancel()
        await board.manager.shutdown()

    app = FastAPI(title="Claude session hub", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    auth = [Depends(_require_auth)]

    def manager() -> SessionManager:
        return app.state.board.manager

    @app.exception_handler(HubError)
    async def _hub_error(_request: Request, exc: HubError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.middleware("http")
    async def _guard(request: Request, call_next):
        host = request.headers.get("host")
        if not host_allowed(host):
            return JSONResponse({"detail": "Host not allowed"}, status_code=403)
        if request.method not in ("GET", "HEAD") and not origin_allowed(request.headers.get("origin"), host):
            return JSONResponse({"detail": "Origin not allowed"}, status_code=403)
        return await call_next(request)

    @app.get("/")
    async def page():
        return FileResponse(_ROOT / "static" / "index.html", headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                       "connect-src 'self'; img-src data:; frame-ancestors 'none'; base-uri 'none'",
        })

    @app.get("/api/sessions/{session_id}/conversation", dependencies=auth)
    async def conversation(session_id: str):
        return {"entries": await asyncio.to_thread(transcripts.conversation, session_id)}

    @app.post("/api/sessions", dependencies=auth)
    async def create(req: NewSession):
        return {"id": (await manager().create(req.cwd, req.prompt, req.name)).id}

    @app.post("/api/sessions/{session_id}/messages", dependencies=auth)
    async def send(session_id: str, req: Message):
        central = app.state.board.central
        if session_id == central.session.id:
            central.ask(req.text)
        else:
            await manager().send(session_id, req.text)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/requests/{request_id}", dependencies=auth)
    async def answer(session_id: str, request_id: str, req: Answer):
        manager().answer(session_id, request_id, req.decision, req.answers, req.message)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/interrupt", dependencies=auth)
    async def interrupt(session_id: str):
        await manager().interrupt(session_id)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/stop", dependencies=auth)
    async def stop(session_id: str):
        await manager().stop(session_id)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/move", dependencies=auth)
    async def move(session_id: str):
        await app.state.board.move_to_hub(session_id)
        return {"ok": True}

    @app.post("/api/auto-updates", dependencies=auth)
    async def auto_updates(req: AutoUpdates):
        app.state.board.central.set_auto_updates(req.on)
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket, token: str = Query(default="")):
        host = websocket.headers.get("host")
        if not host_allowed(host) or not origin_allowed(websocket.headers.get("origin"), host):
            await websocket.close(code=4403)
            return
        await websocket.accept()  # accept first, so the page can read the close code
        if not check_secret(token):
            await websocket.close(code=4401)
            return
        await app.state.board.serve(websocket)

    return app
