from __future__ import annotations

import hashlib
import hmac
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import settings
from app.database import init_db
from app.routers import expenses, notifications, receipts, trips, watches
from app.services.auth_pairing import (
    PAIRED_SESSION_TTL_SECONDS,
    build_phone_pair_payload,
    claim_pair_code,
    detect_all_local_ips,
    detect_lan_ip,
    issue_paired_session_cookie,
    verify_paired_session_cookie,
)
from app.services.bricks import load_bricks_config
from app.services.scheduler import start_scheduler, stop_scheduler
from app.services.updater import check_for_updates, get_current_version

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = BACKEND_DIR.parent
SKILL_FILE = ROOT_DIR / "SKILL.md"
FRONTEND_OUT_DIR = ROOT_DIR / "frontend" / "out"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp_server import (  # noqa: E402
    APP_URI,
    REGISTERED_MODEL_TOOLS,
    REMOTE_HTTP_MCP_CONTEXT,
    mcp as mcp_server_instance,
)


_PROXY_FORWARDING_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "forwarded",
    "cf-connecting-ip",
    "true-client-ip",
)
_LOOPBACK_PEER_IPS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def _build_allowed_hosts() -> list[str]:
    hosts: list[str] = [
        "127.0.0.1:*",
        "127.0.0.1",
        "localhost:*",
        "localhost",
        "[::1]:*",
        "[::1]",
        "testserver",
        "testserver:*",
    ]
    for lan_ip in detect_all_local_ips():
        hosts.extend([f"{lan_ip}:*", lan_ip])
    pub = (settings.public_base_url or "").strip()
    if pub:
        parsed = urlsplit(pub if "://" in pub else f"https://{pub}")
        if parsed.hostname:
            hosts.extend([parsed.hostname.lower(), f"{parsed.hostname.lower()}:*"])
    for raw in (settings.allowed_hosts or "").split(","):
        h = raw.strip().lower()
        if h:
            hosts.append(h)
            if ":" not in h:
                hosts.append(f"{h}:*")
    return list(dict.fromkeys(hosts))


def _parse_host_authority(raw_host: str | None) -> tuple[str, int | None] | None:
    """Strictly parse a Host or Origin netloc authority into `(host_lower, port)`.
    Rejects `@` userinfo, slashes, backslashes, whitespace, control characters, or non-numeric ports.
    """
    if not raw_host:
        return None
    h = raw_host.strip().lower()
    if not h or any(ch in h for ch in ("@", "/", "\\", " ", "\t", "\r", "\n", "\x00")):
        return None
    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return None
        host_part = h[: end + 1]
        rest = h[end + 1 :]
        if not rest:
            return host_part, None
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
        if not port_str.isdigit():
            return None
        port_num = int(port_str)
        if not (1 <= port_num <= 65535):
            return None
        return host_part, port_num
    if ":" in h:
        host_part, port_str = h.rsplit(":", 1)
        if not host_part or ":" in host_part or not port_str.isdigit():
            return None
        port_num = int(port_str)
        if not (1 <= port_num <= 65535):
            return None
        return host_part, port_num
    return h, None


def _is_allowed_host_header(raw_host: str | None) -> bool:
    """Global Host header validation protecting ALL routes (/api/*, /mcp, /) against DNS rebinding."""
    parsed = _parse_host_authority(raw_host)
    if parsed is None:
        return False
    host_only, port = parsed
    host_full = f"{host_only}:{port}" if port is not None else host_only
    for pattern in _build_allowed_hosts():
        pat = pattern.lower()
        if pat == host_full:
            return True
        if pat.endswith(":*") and host_only == pat[:-2]:
            return True
    return False


def _is_allowed_csrf_origin(origin_or_referer: str, request_host: str | None) -> bool:
    """Strict CSRF origin check: requires exact match against the current request Host authority
    OR an explicitly configured CORS origin (preventing cross-port localhost/LAN CSRF attacks).
    """
    raw = (origin_or_referer or "").strip()
    if not raw or raw.lower() == "null" or "\\" in raw:
        return False
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or parsed.username is not None or parsed.password is not None:
        return False
    origin_auth = _parse_host_authority(parsed.netloc)
    if origin_auth is None:
        return False
    origin_host, origin_port = origin_auth
    origin_norm = f"{origin_host}:{origin_port}" if origin_port is not None else origin_host

    # 1. Exact same-authority match against the request's validated Host header
    req_auth = _parse_host_authority(request_host)
    if req_auth is not None:
        req_host, req_port = req_auth
        req_norm = f"{req_host}:{req_port}" if req_port is not None else req_host
        if origin_norm == req_norm:
            return True
        # Handle implicit default ports (http:80 / https:443)
        default_port = 443 if scheme == "https" else 80
        if origin_host == req_host and (origin_port or default_port) == (req_port or default_port):
            return True

    # 2. Explicitly configured trusted CORS origins (exact scheme + host + port)
    origin_base = f"{scheme}://{origin_norm}"
    for allowed in _cors_origins:
        a_parsed = urlsplit(allowed.strip())
        a_auth = _parse_host_authority(a_parsed.netloc)
        if not a_auth:
            continue
        a_norm = f"{a_auth[0]}:{a_auth[1]}" if a_auth[1] is not None else a_auth[0]
        if f"{(a_parsed.scheme or '').lower()}://{a_norm}" == origin_base:
            return True
    return False


# Single-process Streamable HTTP MCP endpoint (`/mcp`) with DNS rebinding protection enabled!
_mcp_http_app = mcp_server_instance.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    host=settings.backend_host or "127.0.0.1",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_build_allowed_hosts(),
    ),
)

SESSION_COOKIE_NAME = "minitrip_session"


def _session_cookie_digest(secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), b"minitrip-web-session-v1", hashlib.sha256).hexdigest()


def _extract_header_token(request: Request) -> str:
    """Extract auth token strictly from HTTP headers (never URL query params to avoid log/history leaks)."""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    for hdr in ("x-access-token", "x-api-key", "x-mcp-token"):
        val = (request.headers.get(hdr) or "").strip()
        if val:
            return val
    return ""


def _has_proxy_forwarding_headers(request: Request) -> bool:
    return any((request.headers.get(h) or "").strip() for h in _PROXY_FORWARDING_HEADERS)


def _is_trusted_local_request(request: Request) -> bool:
    """Trust direct loopback requests from the same computer (desktop browser, local CLI, local Agent)
    so `-Lan` mode stays zero-login locally. Automatically disabled when PUBLIC_BASE_URL is configured
    or any reverse-proxy forwarding header is present.
    """
    if (settings.public_base_url or "").strip():
        return False
    if _has_proxy_forwarding_headers(request):
        return False
    peer = (request.client.host if request.client else "").strip().lower()
    return peer in _LOOPBACK_PEER_IPS


def _is_web_auth_required() -> bool:
    return bool(
        settings.effective_web_token
        or settings.is_non_loopback_bind
        or (settings.public_base_url or "").strip()
    )


def _is_remote_network_peer(request: Request) -> bool:
    """Return True if the TCP peer IP is an actual non-loopback network host (e.g. 192.168.x.x).
    Guarantees remote LAN/WAN clients NEVER bypass auth even if uvicorn was started with
    `--host 0.0.0.0` without setting `BACKEND_HOST=0.0.0.0`.
    """
    peer = (request.client.host if request.client else "").strip().lower()
    if not peer or peer in _LOOPBACK_PEER_IPS or peer == "testclient":
        return False
    return True


def _is_web_authenticated(request: Request) -> bool:
    secret = settings.effective_web_token
    cookie_val = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()

    if secret:
        # Explicit ACCESS_TOKEN mode (VPS/Docker/password-protected): always require token or paired cookie
        if cookie_val and (
            hmac.compare_digest(cookie_val, _session_cookie_digest(secret))
            or verify_paired_session_cookie(cookie_val)
        ):
            return True
        supplied = _extract_header_token(request)
        if supplied and hmac.compare_digest(supplied, secret):
            return True
        return False

    # Any real remote network IP (e.g. LAN phone / hotel Wi-Fi stranger) ALWAYS requires a paired cookie,
    # regardless of BACKEND_HOST setting!
    if _is_remote_network_peer(request):
        return bool(cookie_val and verify_paired_session_cookie(cookie_val))

    # Pure local loopback binding without PUBLIC_BASE_URL or reverse-proxy headers: zero-login locally
    if (
        not settings.is_non_loopback_bind
        and not (settings.public_base_url or "").strip()
        and not _has_proxy_forwarding_headers(request)
    ):
        return True

    # LAN (`0.0.0.0`) or proxied/public mode without ACCESS_TOKEN:
    # 1) Direct local computer (127.0.0.1 / ::1) is auto-trusted without typing any password
    if _is_trusted_local_request(request):
        return True
    # 2) Same-Wi-Fi phones authenticate silently via 30-day HttpOnly paired cookie from QR `#pair=...`
    if cookie_val and verify_paired_session_cookie(cookie_val):
        return True
    return False


def _is_mcp_authenticated(request: Request) -> bool:
    secret = settings.effective_mcp_token
    if secret:
        supplied = _extract_header_token(request)
        return bool(supplied and hmac.compare_digest(supplied, secret))

    # Any real remote network peer without MCP_AUTH_TOKEN / ACCESS_TOKEN is ALWAYS rejected
    if _is_remote_network_peer(request):
        return False

    if (
        not settings.is_non_loopback_bind
        and not (settings.public_base_url or "").strip()
        and not _has_proxy_forwarding_headers(request)
    ):
        return True

    # In `-Lan` mode without MCP_AUTH_TOKEN, allow ONLY direct local loopback calls; block LAN strangers!
    return _is_trusted_local_request(request)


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

_cors_origins = [
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    f"http://127.0.0.1:{settings.backend_port}",
    f"http://localhost:{settings.backend_port}",
]
_lan_ip_cors = detect_lan_ip()
if _lan_ip_cors:
    _cors_origins.append(f"http://{_lan_ip_cors}:{settings.backend_port}")
if settings.public_base_url and settings.public_base_url.strip():
    _cors_origins.append(settings.public_base_url.strip().rstrip("/"))

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys(_cors_origins)),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def optional_access_gate(request: Request, call_next):
    # 0. Global DNS rebinding protection: validate Host header on ALL routes (/api/*, /mcp, /)
    if not _is_allowed_host_header(request.headers.get("host")):
        return JSONResponse(
            status_code=421,
            content={"detail": "Invalid Host header (blocked by DNS rebinding protection)"},
        )

    path = request.url.path
    if request.method == "OPTIONS":
        return await call_next(request)

    # 0b. Cross-site & cross-port CSRF guard on state-changing requests (blocks evil tabs,
    # sandboxed iframes sending `Origin: null`, cross-port localhost/LAN forms, and `Referer` attacks)
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        req_host = request.headers.get("host")
        origin = (request.headers.get("origin") or "").strip()
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        referer = (request.headers.get("referer") or "").strip()

        if origin:
            if not _is_allowed_csrf_origin(origin, req_host):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-origin state-changing request rejected"},
                )
        elif referer:
            if not _is_allowed_csrf_origin(referer, req_host):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-origin Referer on state-changing request rejected"},
                )
        if sec_fetch_site == "cross-site":
            return JSONResponse(
                status_code=403,
                content={"detail": "Cross-site state-changing request rejected"},
            )

    # 1. Remote `/mcp` authentication (local loopback auto-trusted unless ACCESS_TOKEN/MCP_AUTH_TOKEN or proxied)
    if path == "/mcp" or path.startswith("/mcp/"):
        if not _is_mcp_authenticated(request):
            return JSONResponse(
                status_code=401,
                content={"detail": "MCP authentication required (provide Authorization: Bearer <token>)"},
            )
        ctx_tok = REMOTE_HTTP_MCP_CONTEXT.set(True)
        try:
            return await call_next(request)
        finally:
            REMOTE_HTTP_MCP_CONTEXT.reset(ctx_tok)

    # 2. Web / REST API authentication (local loopback auto-trusted; phones pair via 1-time QR `#pair=`)
    if path.startswith("/api/"):
        if path in (
            "/api/health",
            "/api/version",
            "/api/auth/status",
            "/api/auth/login",
            "/api/auth/logout",
            "/api/auth/pair/claim",
        ):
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


class PairClaimRequest(BaseModel):
    code: str


@app.get("/api/auth/status")
def auth_status(request: Request):
    authenticated = _is_web_authenticated(request)
    trusted_local = _is_trusted_local_request(request) and not settings.effective_web_token
    lan_enabled = bool(settings.is_non_loopback_bind or (settings.public_base_url or "").strip())
    return {
        "auth_required": _is_web_auth_required(),
        "authenticated": authenticated,
        "trusted_local": trusted_local,
        "can_pair_phone": authenticated,
        "lan_enabled": lan_enabled,
        "password_login_enabled": bool(settings.effective_web_token),
        "mcp_auth_required": bool(settings.effective_mcp_token or settings.is_non_loopback_bind),
    }


@app.post("/api/auth/login")
def auth_login(payload: LoginRequest, request: Request, response: Response):
    secret = settings.effective_web_token
    if not secret:
        if _is_web_authenticated(request):
            return {"authenticated": True, "auth_required": _is_web_auth_required()}
        raise HTTPException(
            status_code=401,
            detail="当前局域网模式未启用口令登录，请在电脑端点击「手机打开」扫码配对。",
        )
    if not hmac.compare_digest(payload.token.strip(), secret):
        raise HTTPException(status_code=401, detail="访问口令不正确")
    is_https = request.url.scheme == "https" or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_session_cookie_digest(secret),
        max_age=PAIRED_SESSION_TTL_SECONDS,
        httponly=True,
        secure=is_https,
        samesite="lax",
        path="/",
    )
    return {"authenticated": True, "auth_required": True}


@app.post("/api/auth/pair")
def auth_create_pair(request: Request):
    """Mint a 5-minute single-use `#pair=...` QR URL for phone pairing.
    Protected by the `/api/*` auth middleware so only the trusted local computer
    or an already-authenticated session can generate pairing codes.
    """
    return build_phone_pair_payload(request_host=request.headers.get("host"))


@app.post("/api/auth/pair/claim")
def auth_claim_pair(payload: PairClaimRequest, request: Request, response: Response):
    """Exchange a single-use pairing code (read by the frontend from `#pair=...` fragment)
    for a 30-day HttpOnly paired-device session cookie.
    """
    if not claim_pair_code(payload.code):
        raise HTTPException(status_code=401, detail="配对链接已失效或已被使用，请在电脑端重新扫码")
    is_https = request.url.scheme == "https" or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=issue_paired_session_cookie(PAIRED_SESSION_TTL_SECONDS),
        max_age=PAIRED_SESSION_TTL_SECONDS,
        httponly=True,
        secure=is_https,
        samesite="lax",
        path="/",
    )
    return {"authenticated": True, "auth_required": _is_web_auth_required()}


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
