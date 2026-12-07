from __future__ import annotations

import hashlib
import hmac
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import settings
from app.database import init_db
from app.routers import expenses, notifications, receipts, trips, watches
from app.services.bricks import load_bricks_config
from app.services.scheduler import start_scheduler, stop_scheduler
from app.services.updater import check_for_updates, get_current_version

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = BACKEND_DIR.parent
SKILL_FILE = ROOT_DIR / "SKILL.md"
FRONTEND_OUT_DIR = ROOT_DIR / "frontend" / "out"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp_server import APP_URI, REGISTERED_MODEL_TOOLS, mcp as mcp_server_instance  # noqa: E402

# Single-process Streamable HTTP MCP endpoint (`/mcp`) — works directly for remote mobile/cloud Personal Agents!
_mcp_http_app = mcp_server_instance.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    host="0.0.0.0",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

SESSION_COOKIE_NAME = "minitrip_session"


def _session_cookie_digest(secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), b"minitrip-web-session-v1", hashlib.sha256).hexdigest()


def _extract_bearer_or_query_token(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    for hdr in ("x-access-token", "x-api-key", "x-mcp-token"):
        val = (request.headers.get(hdr) or "").strip()
        if val:
            return val
    return (request.query_params.get("token") or "").strip()


def _is_web_authenticated(request: Request) -> bool:
    secret = settings.effective_web_token
    if not secret:
        return True
    cookie_val = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
    if cookie_val and hmac.compare_digest(cookie_val, _session_cookie_digest(secret)):
        return True
    supplied = _extract_bearer_or_query_token(request)
    if supplied and hmac.compare_digest(supplied, secret):
        return True
    return False


def _is_mcp_authenticated(request: Request) -> bool:
    secret = settings.effective_mcp_token
    if not secret:
        return True
    supplied = _extract_bearer_or_query_token(request)
    return bool(supplied and hmac.compare_digest(supplied, secret))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    start_scheduler()
    async with mcp_server_instance.session_manager.run():
        yield
    stop_scheduler()


app = FastAPI(
    title=f"{settings.app_name} API",
    description=(
        "MiniTrip: Lightweight single-process travel workspace for Personal Agents — "
        "itinerary, maps, multi-platform price/availability monitor, multi-currency AA ledger, "
        "receipt inbox, and built-in remote `/mcp` endpoint."
    ),
    version=get_current_version(),
    lifespan=lifespan,
)

_cors_origins = ["*"]
_cors_credentials = False
if settings.public_base_url and settings.public_base_url.strip():
    _cors_origins = [settings.public_base_url.strip().rstrip("/")]
    _cors_credentials = True
elif not settings.effective_web_token:
    # Local zero-auth mode: allow localhost dev ports cleanly
    _cors_origins = ["http://127.0.0.1:3000", "http://localhost:3000", "http://127.0.0.1:8000", "http://localhost:8000"]
    _cors_credentials = True

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def optional_access_gate(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS":
        return await call_next(request)

    # 1. Optional remote MCP authentication (`MCP_AUTH_TOKEN` or fallback `ACCESS_TOKEN`)
    if path == "/mcp" or path.startswith("/mcp/"):
        if not _is_mcp_authenticated(request):
            return JSONResponse(
                status_code=401,
                content={"detail": "MCP authentication required (provide Authorization: Bearer <token>)"},
            )
        return await call_next(request)

    # 2. Optional Web / REST API authentication (`ACCESS_TOKEN` — zero friction locally when unset!)
    if path.startswith("/api/"):
        if path in ("/api/health", "/api/version", "/api/auth/status", "/api/auth/login", "/api/auth/logout"):
            return await call_next(request)
        if not _is_web_authenticated(request):
            return JSONResponse(
                status_code=401,
                content={"detail": "Authentication required"},
            )

    return await call_next(request)


app.include_router(trips.router)
app.include_router(expenses.router)
app.include_router(receipts.router)
app.include_router(watches.router)
app.include_router(notifications.router)

# Mount Streamable HTTP `/mcp` route directly on the main FastAPI router (zero 307 trailing-slash redirect!)
for _mcp_route in _mcp_http_app.routes:
    app.router.routes.append(_mcp_route)


class LoginRequest(BaseModel):
    token: str


@app.get("/api/auth/status")
def auth_status(request: Request):
    return {
        "auth_required": bool(settings.effective_web_token),
        "authenticated": _is_web_authenticated(request),
        "mcp_auth_required": bool(settings.effective_mcp_token),
    }


@app.post("/api/auth/login")
def auth_login(payload: LoginRequest, request: Request, response: Response):
    secret = settings.effective_web_token
    if not secret:
        return {"authenticated": True, "auth_required": False}
    if not hmac.compare_digest(payload.token.strip(), secret):
        raise HTTPException(status_code=401, detail="访问口令不正确")
    is_https = request.url.scheme == "https" or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_session_cookie_digest(secret),
        max_age=60 * 60 * 24 * 30,
        httponly=True,
        secure=is_https,
        samesite="lax",
        path="/",
    )
    return {"authenticated": True, "auth_required": True}


@app.post("/api/auth/logout")
def auth_logout(response: Response):
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"authenticated": False}


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "app": settings.app_name,
        "version": get_current_version(),
        "single_process_ui": (FRONTEND_OUT_DIR / "index.html").exists(),
        "scheduler_enabled": settings.scheduler_enabled,
        "mcp_available": True,
        "mcp_http_path": "/mcp",
        "auth_required": bool(settings.effective_web_token),
        "mcp_auth_required": bool(settings.effective_mcp_token),
    }


@app.get("/api/version")
def get_version_status(force: bool = False):
    return check_for_updates(force=force)


@app.get("/api/bricks")
def get_bricks():
    return load_bricks_config()


@app.get("/api/agent/mcp-config")
def get_agent_mcp_config():
    backend_path = str(BACKEND_DIR)
    stdio_config = {
        "mcpServers": {
            "minitrip": {
                "command": "uv",
                "args": ["--directory", backend_path, "run", "python", "mcp_server.py"],
            }
        }
    }
    remote_http_example = {
        "mcpServers": {
            "minitrip-remote": {
                "url": "https://<your-vps-domain>/mcp",
                "headers": {"Authorization": "Bearer <MCP_AUTH_TOKEN>"},
            }
        }
    }
    guide_md = SKILL_FILE.read_text(encoding="utf-8") if SKILL_FILE.exists() else ""
    return {
        "app_name": settings.app_name,
        "mcp_profile": settings.mcp_tool_profile,
        "mcp_app_uri": APP_URI,
        "cli_command": f"uv --directory {backend_path} run minitrip --help",
        "stdio_config": stdio_config,
        "remote_http_example": remote_http_example,
        "agent_guide_md": guide_md,
        "tools": list(REGISTERED_MODEL_TOOLS),
    }


# --- Single-Process Static Frontend Hosting (Next.js static export in `frontend/out`) ---
if (FRONTEND_OUT_DIR / "_next").exists():
    app.mount("/_next", StaticFiles(directory=str(FRONTEND_OUT_DIR / "_next")), name="next_assets")


@app.get("/{full_path:path}", include_in_schema=False)
def serve_spa(full_path: str):
    if full_path.startswith("api/") or full_path == "api" or full_path == "mcp" or full_path.startswith("mcp/"):
        raise HTTPException(status_code=404, detail="Route not found")
    if not FRONTEND_OUT_DIR.exists():
        raise HTTPException(
            status_code=503,
            detail="前端静态文件尚未构建，请在 frontend 目录运行 `npm run build`。",
        )
    candidate = (FRONTEND_OUT_DIR / full_path).resolve()
    try:
        candidate.relative_to(FRONTEND_OUT_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    if full_path and candidate.is_file():
        return FileResponse(candidate)
    index_file = FRONTEND_OUT_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    raise HTTPException(status_code=404, detail="Not found")
