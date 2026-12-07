from __future__ import annotations

import importlib
import inspect
import logging
import sys
from pathlib import Path

from app.providers.base import BasePriceProvider
from app.providers.generic_web import GenericWebPriceProvider
from app.providers.google_flights import GoogleFlightsProvider
from app.providers.google_hotels import GoogleHotelsProvider
from app.providers.web_availability import WebAvailabilityProvider

logger = logging.getLogger(__name__)


def _discover_custom_providers() -> list[BasePriceProvider]:
    """Auto-discovers user / Personal-Agent authored plugins in `app/providers/custom/*.py`."""
    custom_dir = Path(__file__).resolve().parent / "custom"
    found: list[BasePriceProvider] = []
    if not custom_dir.exists():
        return found

    for py_file in sorted(custom_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        mod_name = f"app.providers.custom.{py_file.stem}"
        try:
            importlib.invalidate_caches()
            if mod_name in sys.modules:
                mod = importlib.reload(sys.modules[mod_name])
            else:
                mod = importlib.import_module(mod_name)
            for _name, obj in inspect.getmembers(mod, inspect.isclass):
                if (
                    issubclass(obj, BasePriceProvider)
                    and obj is not BasePriceProvider
                    and getattr(obj, "id", "")
                ):
                    inst = obj()
                    inst.is_custom = True
                    found.append(inst)
        except Exception as exc:
            logger.warning("Failed to load custom provider %s: %s", mod_name, exc)
    return found


def build_registry() -> dict[str, BasePriceProvider]:
    built_ins: list[BasePriceProvider] = [
        GoogleFlightsProvider(),
        GoogleHotelsProvider(),
        GenericWebPriceProvider(),
        WebAvailabilityProvider(),
    ]
    registry = {p.id: p for p in built_ins}
    for custom in _discover_custom_providers():
        registry[custom.id] = custom
    return registry


PROVIDER_REGISTRY: dict[str, BasePriceProvider] = build_registry()


def reload_custom_providers() -> list[dict]:
    global PROVIDER_REGISTRY
    PROVIDER_REGISTRY = build_registry()
    return list_providers()


def get_provider(provider_id: str) -> BasePriceProvider:
    if provider_id not in PROVIDER_REGISTRY:
        raise KeyError(f"未知的监控插件: {provider_id}")
    return PROVIDER_REGISTRY[provider_id]


def list_providers() -> list[dict]:
    return [p.info() for p in PROVIDER_REGISTRY.values()]
