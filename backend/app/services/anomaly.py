from __future__ import annotations

from dataclasses import dataclass
from statistics import median


@dataclass
class PriceDecision:
    should_notify: bool          # True -> push directly to high-frequency user channel (WeChat/Telegram/Bark)
    notify_agent_hint: bool      # True -> small movement queued for Personal Agent to mention gently
    severity: str                # "normal" | "minor_change" | "drop" | "bug_deal"
    is_anomaly: bool
    drop_percent_vs_baseline: float | None
    drop_percent_vs_median: float | None
    delta_percent_vs_prev: float | None
    summary: str


def evaluate_price_change(
    new_price: float,
    currency: str,
    baseline_price: float | None,
    target_price: float | None,
    drop_percent_threshold: float,
    bug_deal_percent_threshold: float,
    historical_prices: list[float],
    typical_low: float | None = None,
) -> PriceDecision:
    """Two-tier price alerting engine:
    - Major change (target hit, drop >= threshold, or steep bug-deal crash) -> immediate push via WeChat/Telegram/Bark.
    - Minor change (>= 2% move vs previous quote) -> queued as `agent_hint` for Personal Agent to mention gently.
    - Negligible (< 2%) -> recorded silently on chart only.
    """
    ref_baseline = baseline_price or (historical_prices[0] if historical_prices else new_price)
    drop_vs_baseline: float | None = None
    if ref_baseline and ref_baseline > 0:
        drop_vs_baseline = round(((ref_baseline - new_price) / ref_baseline) * 100.0, 2)

    prev_price = historical_prices[0] if historical_prices else None
    delta_vs_prev: float | None = None
    if prev_price and prev_price > 0:
        delta_vs_prev = round(((new_price - prev_price) / prev_price) * 100.0, 2)

    med_price = median(historical_prices) if len(historical_prices) >= 3 else ref_baseline
    drop_vs_median: float | None = None
    if med_price and med_price > 0:
        drop_vs_median = round(((med_price - new_price) / med_price) * 100.0, 2)

    # Tier 1A: Bug-Deal / Steep Crash -> High-priority push
    bug_reasons: list[str] = []
    if drop_vs_median is not None and drop_vs_median >= bug_deal_percent_threshold:
        bug_reasons.append(f"较近期中位价({med_price:,.0f})骤降 {drop_vs_median:.1f}%")
    if typical_low and typical_low > 0:
        below_typical_pct = ((typical_low - new_price) / typical_low) * 100.0
        if below_typical_pct >= max(20.0, bug_deal_percent_threshold - 10.0):
            bug_reasons.append(f"低于平台典型低价({typical_low:,.0f})达 {below_typical_pct:.1f}%")

    if bug_reasons:
        return PriceDecision(
            should_notify=True,
            notify_agent_hint=False,
            severity="bug_deal",
            is_anomaly=True,
            drop_percent_vs_baseline=drop_vs_baseline,
            drop_percent_vs_median=drop_vs_median,
            delta_percent_vs_prev=delta_vs_prev,
            summary=f"🔥 疑似 Bug 价/大跳水！当前 {new_price:,.0f} {currency}（{'；'.join(bug_reasons)}）",
        )

    # Tier 1B: Major Drop / Target Price Hit -> High-frequency channel push
    drop_reasons: list[str] = []
    if target_price is not None and new_price <= target_price:
        drop_reasons.append(f"已跌破目标心理价 {target_price:,.0f} {currency}")
    if drop_vs_baseline is not None and drop_vs_baseline >= drop_percent_threshold:
        drop_reasons.append(f"较基线价({ref_baseline:,.0f})下降 {drop_vs_baseline:.1f}%（≥ 阈值 {drop_percent_threshold:.0f}%）")

    if drop_reasons:
        return PriceDecision(
            should_notify=True,
            notify_agent_hint=False,
            severity="drop",
            is_anomaly=False,
            drop_percent_vs_baseline=drop_vs_baseline,
            drop_percent_vs_median=drop_vs_median,
            delta_percent_vs_prev=delta_vs_prev,
            summary=f"📉 触发降价提醒！当前 {new_price:,.0f} {currency}（{'；'.join(drop_reasons)}）",
        )

    # Tier 2: Minor movement (>= 2% up or down vs previous check) -> Personal Agent soft hint
    if delta_vs_prev is not None and abs(delta_vs_prev) >= 2.0:
        direction = "小幅上涨" if delta_vs_prev > 0 else "小幅回落"
        return PriceDecision(
            should_notify=False,
            notify_agent_hint=True,
            severity="minor_change",
            is_anomaly=False,
            drop_percent_vs_baseline=drop_vs_baseline,
            drop_percent_vs_median=drop_vs_median,
            delta_percent_vs_prev=delta_vs_prev,
            summary=f"{direction} {abs(delta_vs_prev):.1f}%（{prev_price:,.0f} → {new_price:,.0f} {currency}），已留给 Personal Agent 择机提示",
        )

    return PriceDecision(
        should_notify=False,
        notify_agent_hint=False,
        severity="normal",
        is_anomaly=False,
        drop_percent_vs_baseline=drop_vs_baseline,
        drop_percent_vs_median=drop_vs_median,
        delta_percent_vs_prev=delta_vs_prev,
        summary=f"价格平稳：当前 {new_price:,.0f} {currency}",
    )
