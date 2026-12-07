"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import { echarts, LinearGradient } from "@/lib/echartsSlim";
import {
  Flame,
  RefreshCw,
  Plus,
  Trash2,
  ExternalLink,
  AlertTriangle,
  Hotel,
  Plane,
  Train,
  Ticket,
  Utensils,
  Globe,
  CheckCircle2,
  Clock,
  Radar,
  Settings2,
  ChevronDown,
  ChevronUp,
  TrendingDown,
  TrendingUp,
} from "lucide-react";
import { api, escapeHtml, isSafeHttpUrl, PlatformQuote, PriceWatch, ProviderInfo, TripDay } from "@/lib/api";

interface Props {
  tripId: number;
  days: TripDay[];
  watches: PriceWatch[];
  providers: ProviderInfo[];
  onRefresh: () => Promise<void>;
}

const CATEGORY_META: Record<
  string,
  { label: string; icon: React.ComponentType<{ className?: string }> }
> = {
  hotel: { label: "酒店", icon: Hotel },
  flight: { label: "机票", icon: Plane },
  train: { label: "火车票", icon: Train },
  ticket: { label: "门票", icon: Ticket },
  dining: { label: "订餐/放位", icon: Utensils },
  custom: { label: "自定义网页", icon: Globe },
};

const PLATFORM_STYLE: Record<string, { bg: string; fg: string; short: string; label: string }> = {
  booking: { bg: "#1E4E79", fg: "#FFFFFF", short: "B.", label: "Booking" },
  trip: { bg: "#3B6FB6", fg: "#FFFFFF", short: "T", label: "Trip.com" },
  agoda: { bg: "#C95B48", fg: "#FFFFFF", short: "a", label: "Agoda" },
  ctrip: { bg: "#2B80A8", fg: "#FFFFFF", short: "携", label: "携程" },
  fliggy: { bg: "#E09F3E", fg: "#2C2621", short: "飞", label: "飞猪" },
  google_flights: { bg: "#2F6F5E", fg: "#FFFFFF", short: "G", label: "Google Flights" },
  klook: { bg: "#D97736", fg: "#FFFFFF", short: "K", label: "Klook" },
  train_12306: { bg: "#3C8063", fg: "#FFFFFF", short: "铁", label: "12306" },
  official: { bg: "#5C4D40", fg: "#FFFFFF", short: "官", label: "官网" },
};

function buildPlatformAvatarUri(platformCode: string, isAnomaly: boolean): string {
  const style = PLATFORM_STYLE[platformCode] || PLATFORM_STYLE.official;
  const ring = isAnomaly
    ? `<circle cx="20" cy="20" r="18.5" fill="none" stroke="#C96A3B" stroke-width="3.2"/>`
    : `<circle cx="20" cy="20" r="17.5" fill="none" stroke="#FBF8F3" stroke-width="2.5"/>`;
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40" viewBox="0 0 40 40">
    <circle cx="20" cy="20" r="16" fill="${style.bg}"/>
    ${ring}
    <text x="20" y="25.5" text-anchor="middle" font-family="system-ui,-apple-system,sans-serif" font-size="14" font-weight="800" fill="${style.fg}">${style.short}</text>
  </svg>`;
  return `image://data:image/svg+xml;utf8,${encodeURIComponent(svg)}`;
}

function summarizeHiddenFilters(w: PriceWatch): string {
  const extra = (w.extra_params || {}) as Record<string, unknown>;
  const parts: string[] = [];

  if (w.category === "hotel") {
    const adults = typeof extra.adults === "number" ? extra.adults : null;
    const children = typeof extra.children === "number" ? extra.children : 0;
    const rooms = typeof extra.rooms === "number" ? extra.rooms : null;
    if (adults || rooms || children) {
      let occ = `${adults ?? 2}人`;
      if (children > 0) occ += `${children}童`;
      occ += `${rooms ?? 1}间`;
      parts.push(occ);
    }
    if (extra.breakfast === true) parts.push("含早");
    else if (extra.breakfast === false) parts.push("不含早");
    if (extra.free_cancellation === true) parts.push("免费取消");
    if (typeof extra.room_keyword === "string" && extra.room_keyword.trim()) {
      parts.push(`房型:${extra.room_keyword.trim()}`);
    }
    const mode = String(extra.price_mode || "total_tax_included");
    parts.push(mode === "per_night" ? "含税每晚" : "含税总价");
  } else if (w.category === "flight") {
    const adults = typeof extra.adults === "number" ? extra.adults : 1;
    const children = typeof extra.children === "number" ? extra.children : 0;
    const infants = typeof extra.infants === "number" ? extra.infants : 0;
    if (adults > 1 || children > 0 || infants > 0) {
      parts.push(`${adults}成人${children ? `${children}童` : ""}${infants ? `${infants}婴` : ""}`);
    }
    const seatMap: Record<string, string> = {
      premium_economy: "超经",
      business: "商务舱",
      first: "头等舱",
    };
    const seatLabel = seatMap[String(extra.seat || "").toLowerCase()];
    if (seatLabel) parts.push(seatLabel);
    if (extra.max_stops === 0 || extra.non_stop === true) parts.push("直飞");
    else if (typeof extra.max_stops === "number") parts.push(`≤${extra.max_stops}转`);
    if (typeof extra.checked_bags === "number" && extra.checked_bags > 0) {
      parts.push(`含${extra.checked_bags}托运`);
    } else if (typeof extra.carry_on_bags === "number" && extra.carry_on_bags > 0) {
      parts.push("含登机箱");
    }
    if (extra.exclude_basic_economy !== false) parts.push("排除基础经济舱");
    if (typeof extra.departure_time_window === "string" && extra.departure_time_window.trim()) {
      parts.push(`起飞${extra.departure_time_window.trim()}`);
    }
    parts.push("含税总价");
  }

  if (typeof extra.active_until === "string" && extra.active_until.trim()) {
    parts.push(`监控至 ${extra.active_until.trim()}`);
  }
  return parts.join(" · ");
}

function getPriceTrend(w: PriceWatch): {
  direction: "down" | "up" | "flat";
  pct: number;
  diff: number;
} | null {
  if (w.watch_mode === "availability") return null;
  const snaps = w.snapshots || [];
  let prev: number | null = null;
  let curr: number | null = w.last_price;

  if (snaps.length >= 2) {
    prev = snaps[snaps.length - 2].price;
    curr = snaps[snaps.length - 1].price;
  } else if (w.baseline_price && w.last_price != null) {
    prev = w.baseline_price;
    curr = w.last_price;
  }

  if (prev == null || curr == null || prev <= 0) return null;
  const diff = curr - prev;
  const pct = Math.round((Math.abs(diff) / prev) * 1000) / 10;
  if (Math.abs(diff) < 0.01) return { direction: "flat", pct: 0, diff: 0 };
  return { direction: diff < 0 ? "down" : "up", pct, diff };
}

function PriceLineChart({ watch, compact = false }: { watch: PriceWatch; compact?: boolean }) {
  const domRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const dom = domRef.current;
    if (!dom) return;

    const chart = echarts.init(dom);
    const snapshots = watch.snapshots || [];
    const labels = snapshots.map((s) => {
      const d = new Date(s.captured_at);
      return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, "0")}:00`;
    });

    const seriesData = snapshots.map((s) => ({
      value: s.price,
      symbol: buildPlatformAvatarUri(s.platform_code || "official", s.is_anomaly),
      symbolSize: s.is_anomaly ? (compact ? 25 : 31) : (compact ? 20 : 25),
      platform: s.source_platform || "OTA",
      note: s.note,
      currency: s.currency,
      isAnomaly: s.is_anomaly,
    }));

    const markLines: Record<string, unknown>[] = [];
    if (watch.target_price) {
      markLines.push({
        yAxis: watch.target_price,
        name: "目标价",
        lineStyle: { color: "#2F6F5E", type: "dashed", width: 1.6 },
        label: {
          position: "insideStartTop",
          formatter: `目标价 ${watch.target_price} ${watch.currency}`,
          color: "#2F6F5E",
          fontSize: compact ? 10 : 11,
          fontWeight: 600,
          backgroundColor: "rgba(255,255,255,0.92)",
          padding: [2, 6],
          borderRadius: 4,
          distance: 4,
        },
      });
    }

    const markAreas: unknown[] = [];
    if (watch.typical_low && watch.typical_high) {
      markAreas.push([
        {
          name: `常见价带 (${watch.typical_low}~${watch.typical_high})`,
          yAxis: watch.typical_low,
          itemStyle: { color: "rgba(47, 111, 94, 0.06)" },
          label: { color: "#2F6F5E", fontSize: compact ? 10 : 11, position: "insideTopRight" },
        },
        { yAxis: watch.typical_high },
      ]);
    }

    chart.setOption(
      {
        tooltip: {
          trigger: "axis",
          backgroundColor: "#3A312A",
          borderColor: "#3A312A",
          textStyle: { color: "#FBF8F3", fontSize: 12 },
          formatter: (params: Array<{ dataIndex: number }>) => {
            const idx = params[0]?.dataIndex ?? 0;
            const snap = snapshots[idx];
            if (!snap) return "";
            const safeLabel = escapeHtml(labels[idx]);
            const safePrice = escapeHtml(snap.price.toLocaleString());
            const safeCurr = escapeHtml(snap.currency);
            const safePlatform = escapeHtml(snap.source_platform);
            const safeNote = snap.note ? escapeHtml(snap.note) : "";
            return `<div style="padding:3px 5px;">
              <div style="font-weight:700;margin-bottom:4px;">${safeLabel}</div>
              <div>当次最低：<b>${safePrice} ${safeCurr}</b></div>
              <div style="color:#F5C79E;font-size:11px;margin-top:2px;">平台：${safePlatform}</div>
              ${safeNote ? `<div style="color:#E6DEC8;font-size:11px;margin-top:3px;">${safeNote}</div>` : ""}
            </div>`;
          },
        },
        grid: { left: 10, right: 18, top: 34, bottom: 26, containLabel: true },
        xAxis: {
          type: "category",
          data: labels,
          axisLine: { lineStyle: { color: "#E8DFD1" } },
          axisLabel: { color: "#786D62", fontSize: compact ? 10 : 11 },
        },
        yAxis: {
          type: "value",
          scale: true,
          splitLine: { lineStyle: { color: "#F4EFE6" } },
          axisLabel: {
            color: "#786D62",
            fontSize: compact ? 10 : 11,
            formatter: compact ? `{value}` : `{value} ${watch.currency}`,
          },
        },
        series: [
          {
            name: "价格",
            type: "line",
            smooth: 0.28,
            showAllSymbol: true,
            data: seriesData,
            lineStyle: { color: "#6E5A4B", width: 2 },
            areaStyle: {
              color: new LinearGradient(0, 0, 0, 1, [
                { offset: 0, color: "rgba(201, 106, 59, 0.13)" },
                { offset: 1, color: "rgba(201, 106, 59, 0.01)" },
              ]),
            },
            markLine: markLines.length ? { symbol: "none", data: markLines } : undefined,
            markArea: markAreas.length ? { silent: true, data: markAreas } : undefined,
          },
        ],
      },
      true
    );

    const onResize = () => chart.resize();
    window.addEventListener("resize", onResize);
    return () => {
      window.removeEventListener("resize", onResize);
      chart.dispose();
    };
  }, [watch, compact]);

  if (!watch.snapshots || watch.snapshots.length === 0) {
    return (
      <div className="mt-3 rounded-xl border border-dashed border-[#E8DFD1] bg-[#FDFBF7] py-10 text-center text-xs text-[#786D62]">
        暂无历史采样点，点击「立即查价」开始记录真实价格走势。
      </div>
    );
  }

  return <div ref={domRef} className={compact ? "mt-2 h-[225px] w-full" : "mt-3 h-[310px] w-full"} />;
}

export default function PriceRadarPanel({
  tripId,
  days,
  watches,
  providers,
  onRefresh,
}: Props) {
  const [catFilter, setCatFilter] = useState<string>("all");
  const [dayFilter, setDayFilter] = useState<string>("all");
  const [selectedWatchId, setSelectedWatchId] = useState<number | null>(watches[0]?.id ?? null);
  const [expandedMobileId, setExpandedMobileId] = useState<number | null>(null);
  const [checkingId, setCheckingId] = useState<number | null>(null);
  const [checkFeedback, setCheckFeedback] = useState<string | null>(null);
  const [showAddForm, setShowAddForm] = useState(false);

  const [editingSourceId, setEditingSourceId] = useState<number | null>(null);
  const [sourceDraft, setSourceDraft] = useState({
    provider: "google_hotels",
    target_url: "",
    selector_hint: "",
    target_price: "",
    watch_keyword: "",
  });

  const [newWatch, setNewWatch] = useState({
    name: "",
    watch_mode: "price" as "price" | "availability",
    category: "hotel",
    provider: "google_hotels",
    day_number: days[0]?.day_number ?? 1,
    city_or_route: "",
    check_in: "",
    check_out: "",
    room_or_cabin: "",
    target_url: "",
    selector_hint: "",
    watch_keyword: "满席,Sold Out,售罄",
    trigger_when: "disappears" as "appears" | "disappears" | "changed",
    currency: "CNY",
    target_price: "",
    drop_percent_threshold: 12,
    bug_deal_percent_threshold: 35,
    interval_minutes: 240,
  });

  const filteredWatches = useMemo(() => {
    return watches.filter((w) => {
      if (catFilter === "availability") {
        if (w.watch_mode !== "availability" && w.category !== "dining") return false;
      } else if (catFilter !== "all" && w.category !== catFilter) {
        return false;
      }
      if (dayFilter !== "all" && String(w.day_number ?? "") !== dayFilter) return false;
      return true;
    });
  }, [watches, catFilter, dayFilter]);

  const activeWatch = useMemo(
    () =>
      filteredWatches.find((w) => w.id === selectedWatchId) ||
      filteredWatches[0] ||
      null,
    [filteredWatches, selectedWatchId]
  );

  const handleCheckNow = async (watchId: number) => {
    setCheckingId(watchId);
    setCheckFeedback(null);
    try {
      const res = await api.checkWatchNow(watchId);
      setCheckFeedback(
        `${res.status === "ok" ? "✅" : "⚠️"} ${res.message}${
          res.status === "ok" && res.platform && !res.state_text ? `（${res.platform}）` : ""
        }`
      );
      await onRefresh();
    } catch (err) {
      setCheckFeedback(`⚠️ 查价失败：${(err as Error).message}`);
    } finally {
      setCheckingId(null);
    }
  };

  const handleCreateWatch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newWatch.name.trim()) return;
    const isAvail = newWatch.watch_mode === "availability";
    try {
      const created = await api.createWatch(tripId, {
        name: newWatch.name.trim(),
        watch_mode: newWatch.watch_mode,
        category: newWatch.category,
        provider: newWatch.provider,
        day_number: newWatch.day_number || null,
        city_or_route: newWatch.city_or_route,
        check_in: newWatch.check_in || null,
        check_out: newWatch.check_out || null,
        room_or_cabin: newWatch.room_or_cabin,
        target_url: newWatch.target_url || null,
        selector_hint: newWatch.selector_hint || null,
        watch_keyword: isAvail ? newWatch.watch_keyword : "",
        trigger_when: newWatch.trigger_when,
        currency: newWatch.currency,
        target_price: !isAvail && newWatch.target_price ? Number(newWatch.target_price) : null,
        drop_percent_threshold: Number(newWatch.drop_percent_threshold),
        bug_deal_percent_threshold: Number(newWatch.bug_deal_percent_threshold),
        interval_minutes: Number(newWatch.interval_minutes),
      });
      setSelectedWatchId(created.id);
      setExpandedMobileId(created.id);
      setShowAddForm(false);
      setNewWatch({ ...newWatch, name: "", city_or_route: "", room_or_cabin: "", target_url: "", selector_hint: "" });
      setCheckFeedback(null);
      await onRefresh();
    } catch (err) {
      setCheckFeedback(`⚠️ 新建监控失败：${(err as Error).message}`);
    }
  };

  const openEditSource = (w: PriceWatch) => {
    setSourceDraft({
      provider: w.provider || "generic_web",
      target_url: w.target_url || w.last_platform_url || "",
      selector_hint: w.selector_hint || "",
      target_price: w.target_price != null ? String(w.target_price) : "",
      watch_keyword: w.watch_keyword || "",
    });
    setEditingSourceId(w.id);
  };

  const handleSaveSource = async (e: React.FormEvent, watchId: number) => {
    e.preventDefault();
    try {
      await api.updateWatch(watchId, {
        provider: sourceDraft.provider,
        target_url: sourceDraft.target_url.trim() || null,
        selector_hint: sourceDraft.selector_hint.trim() || null,
        target_price: sourceDraft.target_price ? Number(sourceDraft.target_price) : null,
        watch_keyword: sourceDraft.watch_keyword,
      });
      setEditingSourceId(null);
      setCheckFeedback("✅ 已更新数据源与目标链接");
      await onRefresh();
    } catch (err) {
      setCheckFeedback(`⚠️ 更新数据源失败：${(err as Error).message}`);
    }
  };

  const renderDetailBody = (w: PriceWatch, compact: boolean) => {
    const isAvail = w.watch_mode === "availability";
    const directUrl = w.booking_url || w.last_platform_url || w.lowest_platform_url || w.target_url;
    const platLabel = w.last_platform || w.lowest_platform || "目标页面";
    const platformQuotes: PlatformQuote[] =
      Array.isArray(w.platform_quotes) && w.platform_quotes.length > 0
        ? w.platform_quotes
        : Array.isArray((w.extra_params as Record<string, unknown> | undefined)?.last_platform_quotes)
        ? ((w.extra_params as Record<string, unknown>).last_platform_quotes as PlatformQuote[])
        : [];
    const curvePlatforms = (() => {
      if (isAvail) return [];
      const seen = new Map<string, string>();
      for (const s of w.snapshots || []) {
        if (s.platform_code && !seen.has(s.platform_code)) {
          seen.set(s.platform_code, s.source_platform || PLATFORM_STYLE[s.platform_code]?.label || s.platform_code);
        }
      }
      return Array.from(seen.entries());
    })();

    return (
      <div className={compact ? "space-y-3 pt-3 mt-3 border-t border-[#F2ECE2]" : "space-y-3.5"}>
        <div className="flex flex-wrap items-start justify-between gap-2.5">
          {!compact && (
            <div className="min-w-0">
              <h3 className="text-base font-bold text-[#2C2621]">{w.name}</h3>
              <p className="mt-0.5 text-xs text-[#786D62]">
                {isAvail
                  ? `预约放位监控 · ${
                      w.trigger_when === "appears"
                        ? `出现「${w.watch_keyword}」提醒`
                        : w.trigger_when === "disappears"
                        ? `「${w.watch_keyword}」消失时提醒`
                        : "区域文本变动提醒"
                    }`
                  : "节点显示当次最低价平台 · 小变动交由 Agent 提示，大降价/跌破目标价直推"}
              </p>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => (editingSourceId === w.id ? setEditingSourceId(null) : openEditSource(w))}
              className="inline-flex items-center gap-1 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3 py-1.5 text-xs font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] cursor-pointer"
            >
              <Settings2 className="h-3.5 w-3.5" />
              数据源
            </button>
            {isSafeHttpUrl(directUrl) && (
              <a
                href={directUrl}
                target="_blank"
                rel="noopener noreferrer nofollow"
                className={`inline-flex shrink-0 items-center gap-1.5 rounded-xl px-3.5 py-1.5 text-xs font-semibold text-white transition ${
                  isAvail
                    ? "bg-[#2F6F5E] hover:bg-[#24594B]"
                    : "bg-[#C96A3B] hover:bg-[#B2562A]"
                }`}
              >
                {isAvail ? "前往预约页" : `打开最低价（${platLabel}）`}
                <ExternalLink className="h-3.5 w-3.5" />
              </a>
            )}
          </div>
        </div>

        {w.last_error && (
          <div className="rounded-xl border border-[#F0D9B5] bg-[#FDF7EB] px-3 py-2 text-xs text-[#8A5212]">
            ⚠️ 上次查价提示：{w.last_error}
          </div>
        )}

        {editingSourceId === w.id && (
          <form
            onSubmit={(e) => handleSaveSource(e, w.id)}
            className="grid grid-cols-1 gap-2 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] p-3 text-xs sm:grid-cols-2"
          >
            <select
              value={sourceDraft.provider}
              onChange={(e) => setSourceDraft({ ...sourceDraft, provider: e.target.value })}
              className="rounded-lg border border-[#DFD4C5] bg-white px-2.5 py-1.5"
            >
              {providers.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.is_custom ? "[自定义] " : ""}
                  {p.name}
                </option>
              ))}
            </select>
            {isAvail ? (
              <input
                placeholder="监测关键词（逗号分隔）"
                value={sourceDraft.watch_keyword}
                onChange={(e) => setSourceDraft({ ...sourceDraft, watch_keyword: e.target.value })}
                className="rounded-lg border border-[#DFD4C5] bg-white px-2.5 py-1.5"
              />
            ) : (
              <input
                type="number"
                placeholder="目标心理价（可选）"
                value={sourceDraft.target_price}
                onChange={(e) => setSourceDraft({ ...sourceDraft, target_price: e.target.value })}
                className="rounded-lg border border-[#DFD4C5] bg-white px-2.5 py-1.5"
              />
            )}
            <input
              placeholder="目标网页链接 URL"
              value={sourceDraft.target_url}
              onChange={(e) => setSourceDraft({ ...sourceDraft, target_url: e.target.value })}
              className="sm:col-span-2 rounded-lg border border-[#DFD4C5] bg-white px-2.5 py-1.5"
            />
            <input
              placeholder="CSS 选择器或 regex:正则（可选）"
              value={sourceDraft.selector_hint}
              onChange={(e) => setSourceDraft({ ...sourceDraft, selector_hint: e.target.value })}
              className="rounded-lg border border-[#DFD4C5] bg-white px-2.5 py-1.5"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setEditingSourceId(null)}
                className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-1.5 text-[#6B5F54] cursor-pointer"
              >
                取消
              </button>
              <button
                type="submit"
                className="rounded-lg bg-[#2F6F5E] px-3.5 py-1.5 font-semibold text-white cursor-pointer"
              >
                保存
              </button>
            </div>
          </form>
        )}

        {isAvail ? (
          <div className="space-y-3">
            <div
              className={`rounded-xl border p-3.5 text-xs ${
                w.is_available
                  ? "border-[#BCE0D4] bg-[#ECF6F2] text-[#235648]"
                  : "border-[#EFE7DB] bg-[#FBF8F3] text-[#4F453D]"
              }`}
            >
              <div className="font-bold text-sm">
                {w.is_available ? "🎉 检测到可预约放位" : "⏳ 暂未放位，后台持续盯守中"}
              </div>
              <p className="mt-1 opacity-90">
                {w.last_state_text || "点击「立即巡检」获取实时页面状态。"}
              </p>
            </div>

            {w.snapshots.length > 0 && (
              <div className="max-h-48 overflow-y-auto space-y-1.5">
                {[...w.snapshots].reverse().slice(0, 8).map((s) => (
                  <div
                    key={s.id}
                    className="flex items-center justify-between gap-2 rounded-xl border border-[#F2ECE2] bg-[#FDFBF7] px-3 py-2 text-xs"
                  >
                    <span className={s.is_anomaly ? "font-semibold text-[#2F6F5E]" : "text-[#5C4D40]"}>
                      {s.note}
                    </span>
                    <span className="tabular-nums shrink-0 text-[10px] text-[#A89B8D]">
                      {new Date(s.captured_at).toLocaleString()}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        ) : (
          <>
            <PriceLineChart key={`${w.id}-${compact ? "m" : "d"}`} watch={w} compact={compact} />
            {platformQuotes.length > 0 && (
              <div className="border-t border-[#F4EFE6] pt-2.5 space-y-1.5">
                <div className="text-[11px] font-medium text-[#8E8071]">当次各平台比价（点击直达）</div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {platformQuotes.map((q, idx) => {
                    const st = PLATFORM_STYLE[q.platform_code] || PLATFORM_STYLE.official;
                    const isOk = q.status === "ok" && q.price !== null;
                    const statusLabel =
                      q.status === "login_required"
                        ? "需登录看价"
                        : q.status === "sold_out"
                        ? "条件售罄"
                        : q.status === "verification_required"
                        ? "需验证"
                        : q.status === "unavailable"
                        ? "暂不可直连"
                        : "未出价";
                    const pillClass = isOk
                      ? q.is_lowest
                        ? "border-[#BCE0D4] bg-[#ECF6F2] text-[#235648]"
                        : "border-[#E8DFD1] bg-[#FBF8F3] text-[#3A322C] hover:bg-[#F3ECE1]"
                      : q.status === "sold_out"
                      ? "border-amber-200 bg-amber-50/70 text-amber-800"
                      : "border-[#EFE7DB] bg-[#FAF7F2] text-[#9A8A78]";

                    const inner = (
                      <>
                        <span
                          style={{ backgroundColor: st.bg, color: st.fg }}
                          className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[9px] font-extrabold"
                        >
                          {st.short}
                        </span>
                        <span className="font-semibold">{q.platform}</span>
                        {isOk ? (
                          <span className="tabular-nums font-bold">
                            {q.price!.toLocaleString()} {q.currency}
                          </span>
                        ) : (
                          <span className="text-[10px] opacity-85">{statusLabel}</span>
                        )}
                        {isOk && q.is_lowest && (
                          <span className="rounded bg-[#2F6F5E] px-1 py-0.2 text-[9px] font-bold text-white">
                            最低
                          </span>
                        )}
                      </>
                    );

                    const quoteHref = q.booking_url || q.url;
                    return isSafeHttpUrl(quoteHref) ? (
                      <a
                        key={`${q.platform_code}-${idx}`}
                        href={quoteHref}
                        target="_blank"
                        rel="noopener noreferrer nofollow"
                        title={q.note || q.platform}
                        className={`inline-flex items-center gap-1.5 rounded-lg border px-2 py-1 text-[11px] transition ${pillClass}`}
                      >
                        {inner}
                      </a>
                    ) : (
                      <span
                        key={`${q.platform_code}-${idx}`}
                        title={q.note || q.platform}
                        className={`inline-flex items-center gap-1.5 rounded-lg border px-2 py-1 text-[11px] ${pillClass}`}
                      >
                        {inner}
                      </span>
                    );
                  })}
                </div>
              </div>
            )}
            {curvePlatforms.length > 0 && (
              <div className="flex flex-wrap items-center gap-3 border-t border-[#F4EFE6] pt-2.5 text-[11px] text-[#6B5F54]">
                <span className="text-[#A89B8D]">节点平台：</span>
                {curvePlatforms.map(([code, label]) => {
                  const st = PLATFORM_STYLE[code] || PLATFORM_STYLE.official;
                  return (
                    <span key={code} className="inline-flex items-center gap-1.5 font-medium">
                      <span
                        style={{ backgroundColor: st.bg, color: st.fg }}
                        className="inline-flex h-4 w-4 items-center justify-center rounded-full text-[9px] font-extrabold"
                      >
                        {st.short}
                      </span>
                      {label}
                    </span>
                  );
                })}
              </div>
            )}
          </>
        )}
      </div>
    );
  };

  return (
    <div className="space-y-4">
      {/* Top Filter Bar */}
      <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                { id: "all", label: `全部 (${watches.length})` },
                { id: "hotel", label: "酒店" },
                { id: "flight", label: "机票" },
                { id: "train", label: "火车票" },
                { id: "ticket", label: "门票" },
                { id: "availability", label: "订餐/放位" },
              ] as const
            ).map((cat) => (
              <button
                key={cat.id}
                onClick={() => setCatFilter(cat.id)}
                className={`rounded-xl px-3 py-1.5 text-xs font-semibold transition cursor-pointer ${
                  catFilter === cat.id
                    ? "bg-[#C96A3B] text-white shadow-xs"
                    : "border border-[#E8DFD1] bg-[#FBF8F3] text-[#6B5F54] hover:bg-[#F3ECE1]"
                }`}
              >
                {cat.label}
              </button>
            ))}

            <select
              value={dayFilter}
              onChange={(e) => setDayFilter(e.target.value)}
              className="ml-1 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3 py-1.5 text-xs font-semibold text-[#2C2621] focus:border-[#C96A3B] focus:outline-none cursor-pointer"
            >
              <option value="all">按天筛选：全部</option>
              {days.map((d) => (
                <option key={d.id} value={String(d.day_number)}>
                  仅看 Day {d.day_number}
                </option>
              ))}
            </select>
          </div>

          <button
            onClick={() => setShowAddForm((v) => !v)}
            className="inline-flex items-center gap-1.5 rounded-xl bg-[#C96A3B] px-3.5 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] transition cursor-pointer"
          >
            <Plus className="h-3.5 w-3.5" />
            添加监控
          </button>
        </div>

        {checkFeedback && (
          <div className="mt-3 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3.5 py-2 text-xs text-[#3A322C]">
            {checkFeedback}
          </div>
        )}

        {showAddForm && (
          <form
            onSubmit={handleCreateWatch}
            className="mt-4 space-y-3 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] p-4"
          >
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-bold text-[#6B5F54]">监控模式：</span>
              <button
                type="button"
                onClick={() =>
                  setNewWatch({ ...newWatch, watch_mode: "price", category: "hotel", provider: "google_hotels" })
                }
                className={`rounded-lg px-3 py-1 text-xs font-semibold cursor-pointer ${
                  newWatch.watch_mode === "price"
                    ? "bg-[#C96A3B] text-white"
                    : "border border-[#E8DFD1] bg-white text-[#6B5F54]"
                }`}
              >
                价格监控（酒店/机票/车票/门票）
              </button>
              <button
                type="button"
                onClick={() =>
                  setNewWatch({
                    ...newWatch,
                    watch_mode: "availability",
                    category: "dining",
                    provider: "web_availability",
                    interval_minutes: 60,
                  })
                }
                className={`rounded-lg px-3 py-1 text-xs font-semibold cursor-pointer ${
                  newWatch.watch_mode === "availability"
                    ? "bg-[#2F6F5E] text-white"
                    : "border border-[#E8DFD1] bg-white text-[#6B5F54]"
                }`}
              >
                预约/放位监控（餐厅/限量门票）
              </button>
            </div>

            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
              <input
                required
                placeholder={
                  newWatch.watch_mode === "availability"
                    ? "名称（如 银座寿司 TableCheck 放位）"
                    : "标的（如 新宿东急 Stay / PVG -> NRT）"
                }
                value={newWatch.name}
                onChange={(e) => setNewWatch({ ...newWatch, name: e.target.value })}
                className="sm:col-span-2 rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
              />
              <select
                value={newWatch.category}
                onChange={(e) => {
                  const cat = e.target.value;
                  const nextProv =
                    newWatch.watch_mode === "availability"
                      ? "web_availability"
                      : cat === "flight"
                      ? "google_flights"
                      : cat === "hotel"
                      ? "google_hotels"
                      : "generic_web";
                  setNewWatch({ ...newWatch, category: cat, provider: nextProv });
                }}
                className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
              >
                <option value="hotel">酒店</option>
                <option value="flight">机票</option>
                <option value="train">火车票</option>
                <option value="ticket">门票</option>
                <option value="dining">订餐/预约</option>
                <option value="custom">自定义网页</option>
              </select>
              <select
                value={newWatch.day_number}
                onChange={(e) => setNewWatch({ ...newWatch, day_number: Number(e.target.value) })}
                className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
              >
                {days.map((d) => (
                  <option key={d.id} value={d.day_number}>
                    绑定 Day {d.day_number}
                  </option>
                ))}
              </select>

              {newWatch.watch_mode === "availability" ? (
                <>
                  <input
                    required
                    placeholder="预约页 / 放票官网链接 URL"
                    value={newWatch.target_url}
                    onChange={(e) => setNewWatch({ ...newWatch, target_url: e.target.value })}
                    className="sm:col-span-2 rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                  <select
                    value={newWatch.trigger_when}
                    onChange={(e) =>
                      setNewWatch({
                        ...newWatch,
                        trigger_when: e.target.value as "appears" | "disappears" | "changed",
                      })
                    }
                    className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  >
                    <option value="disappears">满席/售罄词消失时提醒</option>
                    <option value="appears">出现可预约词时提醒</option>
                    <option value="changed">监测区域文字变动时提醒</option>
                  </select>
                  <input
                    placeholder="关键词（如 满席,Sold Out）"
                    value={newWatch.watch_keyword}
                    onChange={(e) => setNewWatch({ ...newWatch, watch_keyword: e.target.value })}
                    className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                </>
              ) : (
                <>
                  <input
                    placeholder="目标网页链接 URL（机票可留空，填机场码即可）"
                    value={newWatch.target_url}
                    onChange={(e) => setNewWatch({ ...newWatch, target_url: e.target.value })}
                    className="sm:col-span-2 rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                  <input
                    placeholder="城市/航线（如 PVG -> NRT）"
                    value={newWatch.city_or_route}
                    onChange={(e) => setNewWatch({ ...newWatch, city_or_route: e.target.value })}
                    className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                  <input
                    type="number"
                    placeholder="目标心理价"
                    value={newWatch.target_price}
                    onChange={(e) => setNewWatch({ ...newWatch, target_price: e.target.value })}
                    className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                  <input
                    type="date"
                    value={newWatch.check_in}
                    onChange={(e) => setNewWatch({ ...newWatch, check_in: e.target.value })}
                    className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                  <input
                    type="date"
                    value={newWatch.check_out}
                    onChange={(e) => setNewWatch({ ...newWatch, check_out: e.target.value })}
                    className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                  <input
                    placeholder="CSS 选择器或 regex:正则（可选）"
                    value={newWatch.selector_hint}
                    onChange={(e) => setNewWatch({ ...newWatch, selector_hint: e.target.value })}
                    className="sm:col-span-2 rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                </>
              )}

              <select
                value={newWatch.provider}
                onChange={(e) => setNewWatch({ ...newWatch, provider: e.target.value })}
                className="sm:col-span-2 rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
              >
                {providers.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.is_custom ? "[自定义] " : ""}
                    {p.name}
                  </option>
                ))}
              </select>
              <input
                type="number"
                min={15}
                placeholder="检查间隔(分钟)"
                value={newWatch.interval_minutes}
                onChange={(e) =>
                  setNewWatch({ ...newWatch, interval_minutes: Number(e.target.value) })
                }
                className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
              />
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setShowAddForm(false)}
                  className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-1.5 text-xs text-[#6B5F54] cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="submit"
                  className="rounded-lg bg-[#C96A3B] px-4 py-1.5 text-xs font-semibold text-white cursor-pointer"
                >
                  保存
                </button>
              </div>
            </div>
          </form>
        )}
      </div>

      {/* Main Split: Watch List (Mobile Accordion Inline Chart) + Desktop Right Detail Panel */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        <div className="lg:col-span-5 space-y-2.5">
          {filteredWatches.map((w) => {
            const Icon = CATEGORY_META[w.category]?.icon || Radar;
            const isSelectedDesktop = activeWatch?.id === w.id;
            const isExpandedMobile = expandedMobileId === w.id;
            const isAvailMode = w.watch_mode === "availability";
            const hasBug = !isAvailMode && w.snapshots.some((s) => s.is_anomaly);
            const trend = getPriceTrend(w);
            const platStyle = PLATFORM_STYLE[w.last_platform_code || "official"] || PLATFORM_STYLE.official;

            return (
              <div
                key={w.id}
                className={`rounded-2xl border p-4 transition ${
                  isSelectedDesktop
                    ? "lg:border-[#C96A3B] lg:ring-1 lg:ring-[#C96A3B]/20 border-[#E8DFD1] bg-white shadow-sm"
                    : "border-[#E8DFD1] bg-white/90 hover:bg-white"
                } ${isExpandedMobile ? "border-[#C96A3B] ring-1 ring-[#C96A3B]/15" : ""}`}
              >
                {/* Clickable Card Header */}
                <div
                  onClick={() => {
                    setSelectedWatchId(w.id);
                    setExpandedMobileId((prev) => (prev === w.id ? null : w.id));
                  }}
                  className="flex items-start justify-between gap-2 cursor-pointer"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="inline-flex items-center gap-1 rounded-md bg-[#F3ECE1] px-2 py-0.5 text-[11px] font-semibold text-[#5C4D40]">
                        <Icon className="h-3 w-3" />
                        {CATEGORY_META[w.category]?.label || w.category}
                      </span>
                      {w.day_number && (
                        <span className="rounded-md bg-[#FBF8F3] border border-[#EFE7DB] px-1.5 py-0.5 text-[10px] font-semibold text-[#786D62]">
                          Day {w.day_number}
                        </span>
                      )}
                      {hasBug && (
                        <span className="inline-flex items-center gap-0.5 rounded-md bg-[#FDF0E9] px-1.5 py-0.5 text-[10px] font-bold text-[#C96A3B]">
                          <Flame className="h-3 w-3" />
                          曾现大跳水
                        </span>
                      )}
                      {w.status === "paused_verification" && (
                        <span className="inline-flex items-center gap-0.5 rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">
                          <AlertTriangle className="h-3 w-3" />
                          需验证
                        </span>
                      )}
                      {w.status === "sold_out" && (
                        <span className="inline-flex items-center gap-0.5 rounded-md bg-amber-50 border border-amber-200 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">
                          <AlertTriangle className="h-3 w-3" />
                          条件房型暂售罄
                        </span>
                      )}
                      {w.status === "expired" && (
                        <span className="inline-flex items-center gap-0.5 rounded-md bg-[#F3ECE1] px-1.5 py-0.5 text-[10px] font-semibold text-[#786D62]">
                          已到期停用
                        </span>
                      )}
                    </div>
                    <h4 className="mt-1.5 font-bold text-sm text-[#2C2621] truncate">{w.name}</h4>
                    <p className="mt-0.5 text-xs text-[#786D62] truncate">
                      {isAvailMode
                        ? w.last_state_text || `监测：${w.watch_keyword || "网页变动"}`
                        : `${w.check_in ? `${w.check_in}${w.check_out ? ` ~ ${w.check_out}` : ""}` : "未定日期"}${
                            w.room_or_cabin ? ` · ${w.room_or_cabin}` : ""
                          }`}
                    </p>
                    {!isAvailMode && summarizeHiddenFilters(w) && (
                      <p className="mt-0.5 text-[11px] text-[#8E8071] truncate">
                        {summarizeHiddenFilters(w)}
                      </p>
                    )}
                  </div>

                  {/* Right Price + Soft Inline Trend Arrow */}
                  <div className="text-right shrink-0">
                    {isAvailMode ? (
                      <span
                        className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-bold ${
                          w.is_available
                            ? "bg-[#EBF5F0] text-[#2F6F5E]"
                            : "bg-[#F3ECE1] text-[#786D62]"
                        }`}
                      >
                        {w.is_available ? (
                          <>
                            <CheckCircle2 className="h-3.5 w-3.5" />
                            已放位
                          </>
                        ) : (
                          <>
                            <Clock className="h-3.5 w-3.5" />
                            盯守中
                          </>
                        )}
                      </span>
                    ) : (
                      <>
                        <div className="flex items-baseline justify-end gap-1.5 tabular-nums">
                          {trend && trend.direction === "down" && (
                            <span
                              title={`较上次下降 ${Math.abs(trend.diff).toLocaleString()} ${w.currency}`}
                              className="inline-flex items-center gap-0.5 rounded-full bg-[#EBF5F0] px-1.5 py-0.5 text-[10px] font-bold text-[#2F6F5E]"
                            >
                              <TrendingDown className="h-3 w-3 stroke-[2.2]" />
                              {trend.pct > 0 ? `-${trend.pct}%` : ""}
                            </span>
                          )}
                          {trend && trend.direction === "up" && (
                            <span
                              title={`较上次上涨 ${Math.abs(trend.diff).toLocaleString()} ${w.currency}`}
                              className="inline-flex items-center gap-0.5 rounded-full bg-[#FDEEE9] px-1.5 py-0.5 text-[10px] font-bold text-[#B8543B]"
                            >
                              <TrendingUp className="h-3 w-3 stroke-[2.2]" />
                              {trend.pct > 0 ? `+${trend.pct}%` : ""}
                            </span>
                          )}
                          <span className="text-lg font-extrabold text-[#2C2621]">
                            {w.last_price !== null ? w.last_price.toLocaleString() : "--"}
                            <span className="ml-0.5 text-[11px] font-medium text-[#786D62]">
                              {w.currency}
                            </span>
                          </span>
                        </div>
                        {w.last_platform && (
                          <div className="mt-1 inline-flex items-center gap-1 text-[11px] font-semibold text-[#6B5F54]">
                            <span
                              style={{ backgroundColor: platStyle.bg, color: platStyle.fg }}
                              className="inline-flex h-4 w-4 items-center justify-center rounded-full text-[9px] font-extrabold"
                            >
                              {platStyle.short}
                            </span>
                            {w.last_platform} 最低
                          </div>
                        )}
                      </>
                    )}
                  </div>
                </div>

                {/* Card Action Bar */}
                <div className="mt-3 flex items-center justify-between border-t border-[#F4EFE6] pt-2.5 text-[11px] text-[#786D62]">
                  <span className="tabular-nums truncate">
                    {isAvailMode
                      ? `每 ${w.interval_minutes} 分钟巡检`
                      : `历史最低：${w.lowest_price ? `${w.lowest_price.toLocaleString()} ${w.currency}` : "--"}${
                          w.target_price ? ` · 目标 ${w.target_price}` : ""
                        }`}
                  </span>
                  <div className="flex items-center gap-1.5 shrink-0" onClick={(e) => e.stopPropagation()}>
                    {/* Mobile Expand/Collapse Chart Toggle */}
                    <button
                      type="button"
                      onClick={() => {
                        setSelectedWatchId(w.id);
                        setExpandedMobileId((prev) => (prev === w.id ? null : w.id));
                      }}
                      className="lg:hidden inline-flex items-center gap-0.5 rounded-lg border border-[#E8DFD1] bg-white px-2 py-1 font-semibold text-[#6B5F54] cursor-pointer"
                    >
                      {isExpandedMobile ? (
                        <>
                          收起
                          <ChevronUp className="h-3 w-3" />
                        </>
                      ) : (
                        <>
                          {isAvailMode ? "详情" : "曲线"}
                          <ChevronDown className="h-3 w-3" />
                        </>
                      )}
                    </button>

                    <button
                      onClick={() => handleCheckNow(w.id)}
                      disabled={checkingId === w.id}
                      className="inline-flex items-center gap-1 rounded-lg bg-[#FBF8F3] border border-[#E8DFD1] px-2 py-1 font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer disabled:opacity-50"
                    >
                      <RefreshCw className={`h-3 w-3 ${checkingId === w.id ? "animate-spin" : ""}`} />
                      {checkingId === w.id ? "查询中" : isAvailMode ? "立即巡检" : "立即查价"}
                    </button>

                    <button
                      onClick={async () => {
                        try {
                          if (selectedWatchId === w.id) setSelectedWatchId(null);
                          if (expandedMobileId === w.id) setExpandedMobileId(null);
                          await api.deleteWatch(w.id);
                          await onRefresh();
                        } catch (err) {
                          setCheckFeedback(`⚠️ 删除监控失败：${(err as Error).message}`);
                        }
                      }}
                      className="p-0.5 text-[#C7B9A8] hover:text-[#C96A3B] cursor-pointer"
                      title="删除监控"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>

                {/* Mobile Inline Accordion Detail & Chart */}
                {isExpandedMobile && (
                  <div className="lg:hidden">
                    {renderDetailBody(w, true)}
                  </div>
                )}
              </div>
            );
          })}

          {filteredWatches.length === 0 && (
            <div className="rounded-2xl border border-dashed border-[#DFD4C5] bg-white p-8 text-center text-xs text-[#786D62]">
              暂无监控项。让你的 Personal Agent 按攻略添加真实机票、酒店或放位监控，或点击右上角手动添加。
            </div>
          )}
        </div>

        {/* Desktop Right Detail Card */}
        <div className="hidden lg:block lg:col-span-7">
          {activeWatch ? (
            <div
              key={`desktop-detail-${activeWatch.id}-${activeWatch.watch_mode}`}
              className="rounded-2xl border border-[#E8DFD1] bg-white p-5 shadow-[0_1px_2px_rgba(44,38,33,0.04)]"
            >
              {renderDetailBody(activeWatch, false)}
            </div>
          ) : (
            <div className="rounded-2xl border border-dashed border-[#DFD4C5] bg-white p-12 text-center text-sm text-[#786D62]">
              选择左侧监控项，或让你的 Personal Agent 录入机票、酒店与预约监控。
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
