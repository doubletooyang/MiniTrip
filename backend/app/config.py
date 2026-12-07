from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    app_name: str = "MiniTrip"
    backend_host: str = "0.0.0.0"
    backend_port: int = 8000
    database_path: str = str(ROOT_DIR / "data" / "minitrip.db")
    receipts_dir: str = str(ROOT_DIR / "data" / "receipts")
    browser_profile_dir: str = str(ROOT_DIR / "data" / "browser_profile")
    bricks_config_path: str = str(ROOT_DIR / "bricks.json")
    scheduler_enabled: bool = True
    default_jitter_seconds: int = 300
    http_proxy_url: str | None = None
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
    def effective_web_token(self) -> str | None:
        val = (self.access_token or "").strip()
        return val or None

    @property
    def effective_mcp_token(self) -> str | None:
        val = (self.mcp_auth_token or self.access_token or "").strip()
        return val or None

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
    def resolved_bricks_config_path(self) -> Path:
        raw = Path(self.bricks_config_path)
        if not raw.is_absolute():
            raw = ROOT_DIR / raw
        return raw

    @property
    def sqlalchemy_database_url(self) -> str:
        return f"sqlite:///{self.resolved_database_path.as_posix()}"


settings = Settings()
