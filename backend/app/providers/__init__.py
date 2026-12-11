from __future__ import annotations

import importlib
import inspect
import logging
import sys
from pathlib import Path

from app.providers.base import BasePriceProvider

logger = logging.getLogger(__name__)

# Lazy built-in provider registry: only imports heavy dependencies (`fli`, `curl_cffi`, `bs4`)
# when a specific provider is actually requested, cutting CLI & cold-start time significantly.
_BUILTIN_SPECS: dict[str, tuple[str, str]] = {
    "google_flights": ("app.providers.google_flights", "GoogleFlightsProvider"),
    "google_hotels": ("app.providers.google_hotels", "GoogleHotelsProvider"),
    "generic_web": ("app.providers.generic_web", "GenericWebPriceProvider"),
    "web_availability": ("app.providers.web_availability", "WebAvailabilityProvider"),
}

_PROVIDER_CACHE: dict[str, BasePriceProvider] = {}
_CUSTOM_LOADED = False


def _load_builtin(provider_id: str) -> BasePriceProvider | None:
    spec = _BUILTIN_SPECS.get(provider_id)
    if not spec:
        return None
    if provider_id in _PROVIDER_CACHE:
        return _PROVIDER_CACHE[provider_id]
    mod_name, cls_name = spec
    mod = importlib.import_module(mod_name)
    inst = getattr(mod, cls_name)()
    _PROVIDER_CACHE[provider_id] = inst
    return inst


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
    global _CUSTOM_LOADED
    for pid in _BUILTIN_SPECS:
        _load_builtin(pid)
    for custom in _discover_custom_providers():
        _PROVIDER_CACHE[custom.id] = custom
    _CUSTOM_LOADED = True
    return dict(_PROVIDER_CACHE)


def reload_custom_providers() -> list[dict]:
    global _CUSTOM_LOADED
    # Remove old custom entries while keeping built-ins
    for pid in [k for k in _PROVIDER_CACHE if k not in _BUILTIN_SPECS]:
        _PROVIDER_CACHE.pop(pid, None)
    _CUSTOM_LOADED = False
    build_registry()
    return list_providers()


def get_provider(provider_id: str) -> BasePriceProvider:
    if provider_id in _PROVIDER_CACHE:
        return _PROVIDER_CACHE[provider_id]
    if provider_id in _BUILTIN_SPECS:
        inst = _load_builtin(provider_id)
        if inst is not None:
            return inst
    if not _CUSTOM_LOADED:
        build_registry()
        if provider_id in _PROVIDER_CACHE:
            return _PROVIDER_CACHE[provider_id]
    raise KeyError(f"未知的监控插件: {provider_id}")


def list_providers() -> list[dict]:
    if not _CUSTOM_LOADED or len(_PROVIDER_CACHE) < len(_BUILTIN_SPECS):
        build_registry()
    return [p.info() for p in _PROVIDER_CACHE.values()]


def __getattr__(name: str):
    if name == "PROVIDER_REGISTRY":
        return build_registry()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
