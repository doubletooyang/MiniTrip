from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from app.config import settings

PAIR_CODE_TTL_SECONDS = 300  # 5 minutes
PAIRED_SESSION_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days

_PAIR_LOCK = threading.Lock()
_SECRET_LOCK = threading.Lock()


def _is_likely_virtual_ipv4(ip: str) -> bool:
    """Filter out common virtual/tunnel adapters on Windows/macOS/Linux
    (WSL/Hyper-V 172.17-31.*.1, Docker bridges, Clash/VPN fake-IP 198.18.*, link-local 169.254.*).
    """
    if ip.startswith(("127.", "169.254.", "198.18.", "198.19.", "0.")):
        return True
    parts = ip.split(".")
    if len(parts) != 4:
        return True
    try:
        a, b, _, d = (int(x) for x in parts)
    except ValueError:
        return True
    # Common Docker/WSL/Hyper-V virtual switch subnets (e.g. 172.17.0.1, 172.19.0.1, 172.20-31.x.1)
    if a == 172 and 16 <= b <= 31 and d == 1:
        return True
    return False


def detect_all_local_ips() -> list[str]:
    """Collect all non-loopback IPv4 addresses on this host so Host-header allowlisting
    works across Wi-Fi, Ethernet, and secondary interfaces.
    """
    candidates: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith(("127.", "169.254.", "0.")):
                candidates.append(ip)
    except Exception:
        pass
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
        finally:
            sock.close()
        if ip and not ip.startswith(("127.", "169.254.", "0.")):
            candidates.append(ip)
    except Exception:
        pass
    return list(dict.fromkeys(candidates))


def detect_lan_ip() -> str | None:
    """Detect the best real Wi-Fi/Ethernet LAN IPv4 address for same-Wi-Fi phone access.
    Strongly prefers real router LAN ranges (`192.168.x.x`, `10.x.x.x`) over virtual
    WSL/Hyper-V/Docker adapters such as `172.19.0.1`.
    """
    candidates = detect_all_local_ips()
    if not candidates:
        return None

    def _rank(ip: str) -> tuple[int, str]:
        if _is_likely_virtual_ipv4(ip):
            return (9, ip)
        if ip.startswith("192.168."):
            return (0, ip)
        if ip.startswith("10."):
            return (1, ip)
        if ip.startswith("172."):
            return (2, ip)
        return (3, ip)

    candidates.sort(key=_rank)
    return candidates[0]


def _get_or_create_session_secret() -> str:
    """Internal opaque HMAC signing key for paired-device cookies (`data/.session_secret`).
    Never logged, never printed, and never returned over any API.
    """
    with _SECRET_LOCK:
        secret_file = settings.resolved_database_path.parent / ".session_secret"
        if secret_file.is_file():
            existing = secret_file.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                return existing
        generated = secrets.token_hex(32)
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        secret_file.write_text(generated, encoding="utf-8")
        return generated


def issue_paired_session_cookie(ttl_seconds: int = PAIRED_SESSION_TTL_SECONDS) -> str:
    """Mint a signed, long-lived paired-device cookie (`p1.<exp>.<nonce>.<sig>`)."""
    secret = _get_or_create_session_secret()
    exp = int(time.time()) + max(60, int(ttl_seconds))
    nonce = secrets.token_urlsafe(12)
    body = f"p1.{exp}.{nonce}"
    sig = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_paired_session_cookie(cookie_val: str | None) -> bool:
    """Verify HMAC signature and expiration of a paired-device cookie."""
    raw = (cookie_val or "").strip()
    if not raw.startswith("p1."):
        return False
    parts = raw.split(".")
    if len(parts) != 4:
        return False
    version, exp_str, nonce, sig = parts
    if version != "p1" or not nonce or not sig:
        return False
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp <= int(time.time()):
        return False
    secret = _get_or_create_session_secret()
    body = f"{version}.{exp_str}.{nonce}"
    expected = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _pair_store_path() -> Path:
    return settings.resolved_database_path.parent / ".pair_codes.json"


def _load_pair_store_unlocked(now: float) -> dict[str, float]:
    path = _pair_store_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): float(v)
            for k, v in raw.items()
            if isinstance(v, (int, float)) and float(v) > now
        }
    except Exception:
        return {}


def _save_pair_store_unlocked(store: dict[str, float]) -> None:
    path = _pair_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not store:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(store), encoding="utf-8")
    os.replace(tmp, path)


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def create_pair_code(ttl_seconds: int = PAIR_CODE_TTL_SECONDS) -> tuple[str, int]:
    """Generate a single-use, short-lived pairing code (5 min TTL by default).
    Stored hashed on disk (`data/.pair_codes.json`) so local stdio Agent / CLI and the
    running HTTP server share pairing state seamlessly without storing plaintext codes.
    """
    now = time.time()
    ttl = max(30, min(900, int(ttl_seconds)))
    code = secrets.token_urlsafe(24)
    digest = _hash_code(code)
    with _PAIR_LOCK:
        store = _load_pair_store_unlocked(now)
        store[digest] = now + ttl
        _save_pair_store_unlocked(store)
    return code, ttl


def claim_pair_code(code: str | None) -> bool:
    """Atomically consume a one-time pairing code. Returns True once, False if missing/expired/reused."""
    cleaned = (code or "").strip()
    if not cleaned:
        return False
    now = time.time()
    digest = _hash_code(cleaned)
    with _PAIR_LOCK:
        store = _load_pair_store_unlocked(now)
        expires_at = store.pop(digest, None)
        _save_pair_store_unlocked(store)
    return bool(expires_at is not None and expires_at > now)


def clear_all_pair_codes() -> None:
    """Helper for tests to reset pairing codes cleanly."""
    with _PAIR_LOCK:
        _pair_store_path().unlink(missing_ok=True)


def build_phone_pair_payload(request_host: str | None = None, ttl_seconds: int = PAIR_CODE_TTL_SECONDS) -> dict:
    """Create a one-time `#pair=<code...>` URL suitable for QR code scanning or Agent delivery.
    The code lives in the URL fragment (`#`), so browsers never transmit it in HTTP requests or logs.
    """
    code, ttl = create_pair_code(ttl_seconds=ttl_seconds)
    pub = (settings.public_base_url or "").strip().rstrip("/")
    lan_ip = detect_lan_ip()
    lan_enabled = bool(settings.is_non_loopback_bind or pub)

    if pub:
        base_url = pub
    elif lan_ip:
        base_url = f"http://{lan_ip}:{settings.backend_port}"
    elif request_host:
        parsed = urlsplit(f"http://{request_host}")
        host_part = parsed.netloc or request_host
        base_url = f"http://{host_part}"
    else:
        base_url = f"http://127.0.0.1:{settings.backend_port}"

    return {
        "pair_url": f"{base_url}/#pair={code}",
        "lan_url": base_url,
        "lan_ip": lan_ip,
        "lan_enabled": lan_enabled,
        "expires_in": ttl,
    }
