from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.models import PriceWatch


class VerificationRequiredError(RuntimeError):
    """Raised when a website presents a CAPTCHA / human verification or login gate.
    MiniTrip NEVER bypasses verification; it pauses and hands off to the user.
    """


class BrowserUnavailableError(VerificationRequiredError):
    """Raised when no local browser binary / CDP endpoint is available for a requested
    host-browser action.
    """


class NoMatchingInventoryError(RuntimeError):
    """Raised when a watched hotel/flight has no options matching strict user criteria."""


@dataclass
class ProviderResult:
    price: float | None = None
    currency: str = "CNY"
    source_platform: str = "官方渠道"
    platform_code: str = "official"
    source_url: str | None = None
    typical_low: float | None = None
    typical_high: float | None = None
    is_available: bool | None = None
    state_text: str | None = None
    note: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)


class BasePriceProvider:
    """Lightweight watch-type descriptor for MiniTrip's Browser-Only verification engine.
    Headless OTA scrapers were retired in v0.9.0; all verification runs via the host Agent's
    built-in browser or the user's real desktop Chrome/Edge.
    """

    id: str = ""
    name: str = ""
    categories: list[str] = []
    watch_modes: list[str] = ["price"]
    recommended_interval_minutes: int = 240
    description: str = ""
    is_custom: bool = False

    def info(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "categories": list(self.categories),
            "watch_modes": list(self.watch_modes),
            "recommended_interval_minutes": self.recommended_interval_minutes,
            "description": self.description,
            "execution_mode": "agent_browser",
            "is_custom": self.is_custom,
        }
