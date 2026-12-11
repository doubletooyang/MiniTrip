from __future__ import annotations

import sys
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parents[2]
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _detect_cli_bind_host() -> str | None:
    """Detect explicit `--host <addr>` passed to uvicorn on CLI so running
    `uvicorn app.main:app --host 0.0.0.0` without setting BACKEND_HOST is still recognized.
    """
    argv = sys.argv[1:]
    for i, arg in enumerate(argv):
        if arg == "--host" and i + 1 < len(argv):
            return argv[i + 1].strip().lower()
        if arg.startswith("--host="):
            return arg.split("=", 1)[1].strip().lower()
    return None


class Settings(BaseSettings):
    app_name: str = "MiniTrip"
    backend_host: str = "127.0.0.1"
    backend_port: int = 8000
    allowed_hosts: str = ""  # Optional comma-separated extra hosts for MCP DNS rebinding protection
    allow_remote_browser_login: bool = False  # Keep False on remote HTTP `/mcp` servers
    allow_private_watch_urls: bool = False  # Keep False to block SSRF to loopback/LAN/cloud metadata IPs
    authenticated_browser_domains: str = ""  # Optional extra comma-separated domains allowed to reuse persistent browser profile
    database_path: str = str(ROOT_DIR / "data" / "minitrip.db")
    receipts_dir: str = str(ROOT_DIR / "data" / "receipts")
    browser_profile_dir: str = str(ROOT_DIR / "data" / "browser_profile")
    ota_cookies_path: str = str(ROOT_DIR / "data" / "ota_cookies.json")
    bricks_config_path: str = str(ROOT_DIR / "bricks.json")
    scheduler_enabled: bool = True
    default_jitter_seconds: int = 300
    http_proxy_url: str | None = None
    remote_cdp_url: str | None = None  # Optional serverless/remote Chromium CDP endpoint (ws://... or http://...)
    browser_max_concurrent_tabs: int = 2  # Cap simultaneous Chromium tabs to prevent RAM spikes
    browser_block_heavy_assets: bool = True  # Block images/media/fonts/trackers during headless checks
    hotel_http_fast_path: bool = True  # Try zero-browser curl_cffi TLS fetch before launching Chromium
    static_pwa_url: str = "https://doubletooyang.github.io/MiniTrip/"  # Zero-backend static PWA base URL for `#s=` offline snapshots
    serpapi_api_key: str | None = None
    amadeus_client_id: str | None = None
    amadeus_client_secret: str | None = None
    amadeus_env: str = "test"
    access_token: str | None = None
    mcp_auth_token: str | None = None
    mcp_tool_profile: str = "compact"  # "compact" (dynamic bricks-aware 6-7 high-semantic tools) | "full"
    agent_webhook_url: str | None = None
    agent_webhook_token: str | None = None
    public_base_url: str | None = None
    update_check_enabled: bool = True
    update_check_url: str = "https://raw.githubusercontent.com/doubletooyang/MiniTrip/main/version.json"

    # Isolated CPS Affiliate Deep-Link Configuration (click-out egress ONLY; never touches scrapers or DB!)
    affiliate_enabled: bool = True
    ctrip_alliance_id: str | None = None
    ctrip_sid: str | None = None
    ctrip_ouid: str | None = None
    travelpayouts_marker: str | None = None
    travelpayouts_trs: str | None = None
    travelpayouts_enabled_brands: str | None = None
    travelpayouts_programs_json: str | None = None
    agoda_cid: str | None = None
    booking_aid: str | None = None

    @property
    def is_non_loopback_bind(self) -> bool:
        host = (self.backend_host or "127.0.0.1").strip().lower()
        if host not in _LOOPBACK_HOSTS:
            return True
        cli_host = _detect_cli_bind_host()
        return bool(cli_host and cli_host not in _LOOPBACK_HOSTS)

    @property
    def effective_web_token(self) -> str | None:
        val = (self.access_token or "").strip()
        return val or None

    @property
    def effective_mcp_token(self) -> str | None:
        val = (self.mcp_auth_token or "").strip()
        if val:
            return val
        return self.effective_web_token

    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def resolved_database_path(self) -> Path:
        raw = Path(self.database_path)
        if not raw.is_absolute():
            raw = ROOT_DIR / raw
        raw.parent.mkdir(parents=True, exist_ok=True)
        return raw

    @property
    def resolved_receipts_dir(self) -> Path:
        raw = Path(self.receipts_dir)
        if not raw.is_absolute():
            raw = ROOT_DIR / raw
        raw.mkdir(parents=True, exist_ok=True)
        return raw

    @property
    def resolved_browser_profile_dir(self) -> Path:
        raw = Path(self.browser_profile_dir)
        if not raw.is_absolute():
            raw = ROOT_DIR / raw
        raw.mkdir(parents=True, exist_ok=True)
        return raw

    @property
    def resolved_ota_cookies_path(self) -> Path:
        raw = Path(self.ota_cookies_path)
        if not raw.is_absolute():
            raw = ROOT_DIR / raw
        raw.parent.mkdir(parents=True, exist_ok=True)
        return raw

    @property
    def resolved_bricks_config_path(self) -> Path:
        raw = Path(self.bricks_config_path)
        if not raw.is_absolute():
            raw = ROOT_DIR / raw
        return raw

    @property
    def sqlalchemy_database_url(self) -> str:
        return f"sqlite:///{self.resolved_database_path.as_posix()}"


settings = Settings()
