from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from app.models import PriceWatch


class VerificationRequiredError(RuntimeError):
    """Raised when a website presents a CAPTCHA / human verification or login gate.
    MiniTrip NEVER bypasses verification; it pauses the watch and notifies the user.
    """


class BrowserUnavailableError(VerificationRequiredError):
    """Raised in zero-Chromium Cloud-VM environments (Mode A) when a dynamic SPA / OTA
    requires browser rendering that is not installed locally, handing off cleanly to
    L3 host-browser verification (`paused_verification` + `host_verification_request`).
    """


class NoMatchingInventoryError(RuntimeError):
    """Raised when a hotel/flight page loads with live inventory (or explicit sold-out banner),
    but 0 options match the user's strict hidden filter criteria (e.g., breakfast included,
    free cancellation, room keyword, or flight constraints).
    MiniTrip NEVER silently downgrades to an ineligible cheaper option; it marks the watch
    `sold_out` and queues an `agent_hint` so the Personal Agent can consult the user.
    """


@dataclass
class ProviderResult:
    price: float | None = None
    currency: str = "CNY"
    source_platform: str = "官网"
    platform_code: str = "official"
    source_url: str | None = None
    typical_low: float | None = None
    typical_high: float | None = None
    # Fields for webpage availability / slot monitoring mode
    is_available: bool | None = None
    state_text: str | None = None
    note: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)


class BasePriceProvider(ABC):
    id: str = ""
    name: str = ""
    categories: list[str] = []
    watch_modes: list[str] = ["price"]  # ["price"] | ["availability"] | ["price", "availability"]
    recommended_interval_minutes: int = 240
    description: str = ""
    is_custom: bool = False

    @abstractmethod
    async def fetch_price(self, watch: PriceWatch) -> ProviderResult:
        """Fetch latest price or webpage availability state for a given watch."""

    def info(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "categories": self.categories,
            "watch_modes": self.watch_modes,
            "recommended_interval_minutes": self.recommended_interval_minutes,
            "description": self.description,
            "is_custom": self.is_custom,
        }
