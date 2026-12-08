import asyncio
import hmac
import json
import os
import secrets
import threading
import uuid
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.genai import types
from pydantic import BaseModel

from aivar_agent import tools
from aivar_agent.agent import (
    _build_client,
    call_gemini,
)
from aivar_agent.agent import (
    run_agent as core_run_agent,
)
from aivar_agent.config import (
    MODELS,
    STATIC_DIR,
    WORKSPACE_DIR,
    build_allowed_origins,
    get_server_port,
)
from aivar_agent.tools import (
    _safe_path,
    list_files,
    read_file,
    run_command,
    undo_last_checkpoint,
)

load_dotenv(encoding="utf-8-sig")
SESSION_TOKEN = secrets.token_urlsafe(32)
RENDER_HOST = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip().lower()
IS_RENDER = os.getenv("RENDER", "").strip().lower() == "true" or bool(RENDER_HOST)
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "[::1]", "testserver"]
if IS_RENDER:
    ALLOWED_HOSTS.extend(["*.onrender.com", "aivar-coding-agent.onrender.com"])
    if RENDER_HOST and RENDER_HOST not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(RENDER_HOST)
PUBLIC_API_PATHS = {"/api/session"}


class LocalhostCORSMiddleware:
    """Dynamic CORS middleware deriving allowed origins from env port and validated Host header."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _get_header(scope: dict, name: bytes) -> str | None:
        for raw_name, raw_value in scope.get("headers", []):
            if raw_name.lower() == name:
                return raw_value.decode("latin-1").strip()
        return None

    @staticmethod
    def _is_render_origin(origin: str) -> bool:
        if not IS_RENDER or not origin.startswith("https://"):
            return False
        host = origin[len("https://"):].split("/")[0].lower()
        return host.endswith(".onrender.com") or (bool(RENDER_HOST) and host == RENDER_HOST)

    async def __call__(self, scope: dict, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        origin = self._get_header(scope, b"origin")
        host_header = self._get_header(scope, b"host")
        allowed_origins = set(build_allowed_origins(host_header))
        if IS_RENDER and RENDER_HOST:
            allowed_origins.add(f"https://{RENDER_HOST}")
        origin_allowed = origin is not None and (
            origin in allowed_origins or self._is_render_origin(origin)
        )
        
        method = scope.get("method", "GET").upper()
        if method == "OPTIONS" and self._get_header(scope, b"access-control-request-method"):
            if origin_allowed and origin is not None:
                resp = PlainTextResponse(
                    "OK",
                    status_code=200,
                    headers={
                        "Access-Control-Allow-Origin": origin,
                        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type, X-Session-Token",
                        "Vary": "Origin",
                    },
                )
            else:
                resp = PlainTextResponse("Disallowed CORS origin", status_code=403)
            await resp(scope, receive, send)
            return

        async def send_with_cors(message: dict) -> None:
            if message.get("type") == "http.response.start" and origin_allowed and origin is not None:
                headers = list(message.get("headers", []))
                headers.append((b"access-control-allow-origin", origin.encode("latin-1")))
                headers.append((b"vary", b"Origin"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_cors)


class SessionTokenMiddleware:
    """ASGI middleware enforcing per-process session tokens on /api/* routes (except /api/session) and WebSockets."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _extract_token(scope: dict) -> str | None:
        for raw_name, raw_value in scope.get("headers", []):
            if raw_name.lower() == b"x-session-token":
                return raw_value.decode("latin-1").strip()
        query_string = scope.get("query_string", b"").decode("latin-1")
        params = parse_qs(query_string, keep_blank_values=False)
        tokens = params.get("token")
        return tokens[0].strip() if tokens else None

    @staticmethod
    def _is_valid_token(provided: str | None) -> bool:
        if not provided:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), SESSION_TOKEN.encode("utf-8"))

    async def __call__(self, scope: dict, receive, send):
        scope_type = scope.get("type")
        if scope_type == "http":
            method = scope.get("method", "GET").upper()
            path = scope.get("path", "")
            if path.startswith("/api/") and method != "OPTIONS" and path not in PUBLIC_API_PATHS:
                if not self._is_valid_token(self._extract_token(scope)):
                    response = JSONResponse(
                        {"detail": "Invalid or missing session token."},
                        status_code=401,
                    )
                    await response(scope, receive, send)
                    return
        elif scope_type == "websocket":
            if not self._is_valid_token(self._extract_token(scope)):
                await send({"type": "websocket.close", "code": 1008})
                return

        await self.app(scope, receive, send)


app = FastAPI(title="AIVAR Autonomous Agent Workbench", version="2.5")

app.add_middleware(SessionTokenMiddleware)
app.add_middleware(LocalhostCORSMiddleware)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=ALLOWED_HOSTS,
)


class WebSessionState:
    def __init__(self):
        self.history: list[types.Content] = []
        self.plan: list[str] = []
        self.plan_completed: list[str] = []
        self.total_tokens: int = 0
        self.steps_used: int = 0
        self.active_model: str = MODELS[0]
        self.pending_approval: dict | None = None
        self.is_running: bool = False
        self.recent_calls: list[str] = []
        self.cancel_event: threading.Event = threading.Event()

    def reset(self):
        self.cancel_event.set()
        self.history.clear()
        self.plan.clear()
        self.plan_completed.clear()
        self.total_tokens = 0
        self.steps_used = 0
        self.active_model = MODELS[0]
        self.is_running = False
        self.recent_calls.clear()
        if self.pending_approval:
            event = self.pending_approval.get("event")
            if event:
                event.set()
            future = self.pending_approval.get("future")
            if future and not future.done():
                future.set_result(False)
        self.pending_approval = None
        self.cancel_event = threading.Event()
        tools._CURRENT_PLAN = []


session = WebSessionState()


def get_workspace_tree() -> list[dict]:
    """Scans WORKSPACE_DIR and returns structured file and directory metadata."""
    entries = []
    for root, dirs, files in os.walk(WORKSPACE_DIR):
        dirs[:] = sorted(d for d in dirs if d not in {"__pycache__", ".git", ".pytest_cache"})
        rel_root = Path(root).relative_to(WORKSPACE_DIR)
        for d in sorted(dirs):
            rel_d = (rel_root / d).as_posix()
            entries.append({"path": rel_d, "type": "directory", "name": d})
        for f in sorted(files):
            rel_f = (rel_root / f).as_posix()
            full_path = Path(root) / f
            size = full_path.stat().st_size if full_path.exists() else 0
            ext = Path(f).suffix.lower()
            entries.append({"path": rel_f, "type": "file", "name": f, "size": size, "ext": ext})
    return entries


def get_checkpoints_list() -> list[dict]:
    """Inspects workspace/.git commits to list checkpoints."""
    git_dir = WORKSPACE_DIR / ".git"
    if not git_dir.exists():
        return []

    proc = tools._git("log", "--pretty=format:%h|%s|%cr", "-n", "30")
    if proc.returncode != 0 or not proc.stdout.strip():
        return []

    checkpoints = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("|", 2)
        if len(parts) == 3:
            h, msg, rel_time = parts
            checkpoints.append({"hash": h, "message": msg, "time": rel_time})
        elif len(parts) == 2:
            h, msg = parts
            checkpoints.append({"hash": h, "message": msg, "time": "recently"})
    return checkpoints


class ChatRequest(BaseModel):
    prompt: str
    auto_approve: bool = False
    max_steps: int = 15


class ApproveRequest(BaseModel):
    approved: bool
    approval_id: str | None = None


@app.get("/")
def serve_index():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="static/index.html not found.")
    return FileResponse(str(index_path))


@app.get("/api/session")
def get_session_token():
    """Returns the per-process session token for same-origin UI requests."""
    return JSONResponse({"token": SESSION_TOKEN}, headers={"Cache-Control": "no-store"})


@app.get("/api/workspace")
def get_workspace():
    """Lists current files inside workspace/ via list_files and structured tree."""
    raw = list_files(".")
    tree = get_workspace_tree()
    return {"files": tree, "raw": raw}


@app.get("/api/checkpoints")
def get_checkpoints():
    """Returns list of recent Git checkpoints in workspace/.git."""
    return {"checkpoints": get_checkpoints_list()}


@app.get("/api/file")
def get_file_content(path: Annotated[str, Query(description="Workspace relative file path")]):
    """Returns file content safely using read_file and _safe_path."""
    try:
        target = _safe_path(path)
        if not target.exists() or not target.is_file():
            return JSONResponse({"error": f"File '{path}' not found.", "path": path}, status_code=404)
        content = read_file(path)
        if content.startswith("Error"):
            return JSONResponse({"error": content, "path": path}, status_code=400)
        return {"path": path, "content": content}
    except ValueError as e:
        return JSONResponse({"error": str(e), "path": path}, status_code=403)
    except Exception as e:
        return JSONResponse({"error": f"Error reading file '{path}': {e}", "path": path}, status_code=500)


@app.post("/api/approve")
def handle_approval(req: ApproveRequest):
    """Handles [y/n] human approval before executing shell commands."""
    if not session.pending_approval:
        return JSONResponse({"status": "error", "message": "No pending command awaiting approval."}, status_code=400)

    if req.approval_id and session.pending_approval.get("id") != req.approval_id:
        return JSONResponse({"status": "error", "message": "Approval ID mismatch."}, status_code=400)

    data = session.pending_approval.get("data")
    if data is not None:
        data["approved"] = req.approved
    event = session.pending_approval.get("event")
    if event:
        event.set()

    future = session.pending_approval.get("future")
    if future and not future.done():
        future.set_result(req.approved)

    session.pending_approval = None
    return {"status": "ok", "approved": req.approved}


@app.post("/api/undo")
def handle_undo():
    """Calls undo_last_checkpoint() and returns rollback message + refreshed workspace tree and checkpoints."""
    msg = undo_last_checkpoint()
    tree = get_workspace_tree()
    checkpoints = get_checkpoints_list()
    return {"message": msg, "files": tree, "checkpoints": checkpoints}


@app.post("/api/reset")
def handle_reset():
    """Clears active web session history, telemetry, and pending approvals."""
    session.reset()
    tree = get_workspace_tree()
    checkpoints = get_checkpoints_list()
    return {
        "status": "ok",
        "message": "Session and execution state cleanly reset.",
        "files": tree,
        "checkpoints": checkpoints,
    }


def parse_diff(raw_diff: str) -> list[dict]:
    """Parses unified diff into structured lines with type annotations."""
    lines = []
    for line in raw_diff.splitlines():
        if line.startswith("---") or line.startswith("+++"):
            lines.append({"type": "header", "text": line})
        elif line.startswith("@@"):
            lines.append({"type": "range", "text": line})
        elif line.startswith("+"):
            lines.append({"type": "add", "text": line})
        elif line.startswith("-"):
            lines.append({"type": "del", "text": line})
        else:
            lines.append({"type": "context", "text": line})
    return lines


def run_agent(
    user_prompt: str,
    queue: asyncio.Queue,
    loop: asyncio.AbstractEventLoop,
    auto_approve: bool = False,
    max_steps: int = 15,
) -> dict:
    """Transport & HITL approval wrapper around the shared core loop in aivar_agent.agent."""
    def emit(event: dict):
        line = f"data: {json.dumps(event)}\n\n"
        loop.call_soon_threadsafe(queue.put_nowait, line)

    session.is_running = True
    session.cancel_event = threading.Event()
    last_diff_lines: list[dict] = []

    def handle_event(event: dict) -> None:
        nonlocal last_diff_lines
        etype = event.get("type")

        if etype == "step_start":
            session.steps_used = event.get("step", session.steps_used)
            emit(event)
        elif etype == "telemetry":
            session.total_tokens = event.get("tokens", session.total_tokens)
            session.active_model = event.get("model", session.active_model)
            emit(event)
        elif etype == "plan_update":
            session.plan = list(event.get("tasks", []))
            session.plan_completed = list(event.get("completed", []))
            emit(event)
            emit({"type": "plan", "tasks": session.plan, "completed": session.plan_completed})
        elif etype == "diff_ready":
            last_diff_lines = parse_diff(event.get("diff", ""))
            emit({
                "type": "diff_ready",
                "step": event.get("step"),
                "file_path": event.get("file_path", ""),
                "diff": event.get("diff", ""),
                "diff_lines": last_diff_lines,
            })
        elif etype == "tool_call":
            last_diff_lines = []
            emit(event)
        elif etype == "tool_result":
            emit({**event, "diff_lines": last_diff_lines})
            last_diff_lines = []
        elif etype == "file_mutation":
            tree = get_workspace_tree()
            checkpoints = get_checkpoints_list()
            emit({
                "type": "file_updated",
                "file_path": event.get("file_path", ""),
                "tool": event.get("tool", ""),
                "files": tree,
                "checkpoints": checkpoints,
            })
            emit({"type": "workspace_updated", "files": tree, "checkpoints": checkpoints})
        elif etype == "assistant_done":
            emit(event)
            emit({**event, "type": "assistant_message"})
        elif etype == "done":
            emit(event)
        else:
            emit(event)

    def confirm_command(cmd: str, step: int) -> bool:
        approval_id = str(uuid.uuid4())
        approval_event = threading.Event()
        approval_data = {"approved": False}
        session.pending_approval = {
            "id": approval_id,
            "command": cmd,
            "step": step,
            "event": approval_event,
            "data": approval_data,
        }
        emit({
            "type": "approval_required",
            "step": step,
            "tool": "run_command",
            "command": cmd,
            "approval_id": approval_id,
        })
        approval_event.wait(timeout=300)
        return bool(approval_data["approved"]) and not session.cancel_event.is_set()

    try:
        return core_run_agent(
            user_prompt=user_prompt,
            messages=session.history,
            max_steps=max_steps,
            auto_approve=auto_approve,
            quiet=True,
            on_event=handle_event,
            confirm_command=confirm_command,
            cancel=session.cancel_event,
            client_factory=_build_client,
            llm_caller=call_gemini,
            tool_overrides={"run_command": run_command},
            recent_calls=session.recent_calls,
        )
    finally:
        session.is_running = False
        loop.call_soon_threadsafe(queue.put_nowait, None)


@app.post("/api/chat")
async def chat_endpoint(req: ChatRequest):
    """Runs agent in a background thread and streams SSE events via asyncio.Queue with 1s heartbeats."""
    if session.is_running:
        return JSONResponse({"error": "An agent run is currently in progress."}, status_code=409)

    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    thread = threading.Thread(
        target=run_agent,
        args=(req.prompt, queue, loop),
        kwargs={"auto_approve": req.auto_approve, "max_steps": req.max_steps},
        daemon=True,
    )
    thread.start()

    async def sse_stream():
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=1.0)
                    if item is None:
                        break
                    yield item
                except TimeoutError:
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            session.cancel_event.set()
            if session.pending_approval:
                event = session.pending_approval.get("event")
                if event:
                    event.set()
                session.pending_approval = None
            raise

    return StreamingResponse(
        sse_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "Content-Type": "text/event-stream; charset=utf-8",
            "X-Accel-Buffering": "no",
        },
    )


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("aivar_agent.server:app", host="127.0.0.1", port=get_server_port() or 8000, reload=False)