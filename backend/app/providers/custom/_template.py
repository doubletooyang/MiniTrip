"""MiniTrip Custom Monitor Plugin Template (copy to e.g. `my_restaurant.py` to activate).

Any `BasePriceProvider` subclass in a non-underscore `.py` file inside
`backend/app/providers/custom/` is auto-discovered by MiniTrip at startup.
"""
from __future__ import annotations

from app.models import PriceWatch
from app.providers.base import BasePriceProvider, ProviderResult


class ExampleCustomProvider(BasePriceProvider):
    id = "custom_example"
    name = "自定义监控插件示例"
    categories = ["dining", "ticket", "hotel", "train"]
    watch_modes = ["price", "availability"]
    recommended_interval_minutes = 120
    description = "复制此模板让 Personal Agent 快速接入任意预约站、12306 或细分平台。"
    is_custom = True

    async def fetch_price(self, watch: PriceWatch) -> ProviderResult:
        # Implement polite HTTP/API query here and return price or is_available status.
        return ProviderResult(
            price=watch.last_price,
            currency=watch.currency or "CNY",
            source_platform="Custom",
            platform_code="official",
            source_url=watch.target_url,
            is_available=False,
            state_text="模板示例，请由 Agent 填充实际查询逻辑",
            note="模板示例",
        )
