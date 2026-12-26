"""Lightweight browser-only watch descriptor registry.

Retains stable provider IDs (`google_flights`, `google_hotels`, `generic_web`,
`web_availability`) for DB/API/UI compatibility without bundling or invoking
brittle headless OTA scrapers (`fli`, `curl_cffi`, `bs4`).
"""

from __future__ import annotations

from app.providers.base import BasePriceProvider


class _BrowserDescriptor(BasePriceProvider):
    def __init__(
        self,
        *,
        pid: str,
        name: str,
        categories: list[str],
        watch_modes: list[str],
        recommended_interval_minutes: int,
        description: str,
    ) -> None:
        self.id = pid
        self.name = name
        self.categories = categories
        self.watch_modes = watch_modes
        self.recommended_interval_minutes = recommended_interval_minutes
        self.description = description
        self.is_custom = False


_BUILTIN_PROVIDERS: dict[str, BasePriceProvider] = {
    "google_flights": _BrowserDescriptor(
        pid="google_flights",
        name="机票浏览器核价（携程 / Google Flights / Trip.com）",
        categories=["flight"],
        watch_modes=["price"],
        recommended_interval_minutes=240,
        description="通过宿主内置浏览器或本机真实浏览器直达预编译深链核验含税机票总价，零无头爬虫拦截。",
    ),
    "google_hotels": _BrowserDescriptor(
        pid="google_hotels",
        name="酒店浏览器核价（携程 / Trip.com / Booking）",
        categories=["hotel"],
        watch_modes=["price"],
        recommended_interval_minutes=240,
        description="通过宿主内置浏览器或本机真实浏览器直达含日期详情页核验整段含税总价与会员价。",
    ),
    "generic_web": _BrowserDescriptor(
        pid="generic_web",
        name="任意网页浏览器核价",
        categories=["hotel", "flight", "ticket", "train", "custom"],
        watch_modes=["price"],
        recommended_interval_minutes=240,
        description="打开指定网页链接，通过浏览器价格蒸馏器或截图核验最新价格。",
    ),
    "web_availability": _BrowserDescriptor(
        pid="web_availability",
        name="预约放位浏览器巡检（餐厅 / 博物馆 / 限量门票）",
        categories=["dining", "ticket", "custom"],
        watch_modes=["availability"],
        recommended_interval_minutes=60,
        description="通过宿主内置浏览器或本机真实浏览器打开预约页核验是否放位/余票变化。",
    ),
}


def build_registry() -> dict[str, BasePriceProvider]:
    return dict(_BUILTIN_PROVIDERS)


def reload_custom_providers() -> list[dict]:
    return list_providers()


def get_provider(provider_id: str) -> BasePriceProvider:
    if provider_id in _BUILTIN_PROVIDERS:
        return _BUILTIN_PROVIDERS[provider_id]
    raise KeyError(f"未知的监控类型: {provider_id}")


def list_providers() -> list[dict]:
    return [p.info() for p in _BUILTIN_PROVIDERS.values()]


def __getattr__(name: str):
    if name == "PROVIDER_REGISTRY":
        return build_registry()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
