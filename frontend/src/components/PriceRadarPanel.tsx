"use client";

import React, { useMemo, useState } from "react";
import { PriceTrendSvgChart } from "@/components/MiniCharts";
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
import { api, isSafeHttpUrl, PlatformQuote, PriceWatch, ProviderInfo, TripDay } from "@/lib/api";
import { AppLang, tr, useAppLang } from "@/lib/i18n";

interface Props {
  tripId: number;
  days: TripDay[];
  watches: PriceWatch[];
  providers: ProviderInfo[];
  isSnapshotMode?: boolean;
  isOffline?: boolean;
  onRefresh: () => Promise<void>;
}

const CATEGORY_META: Record<
  string,
  { labelEn: string; labelZh: string; icon: React.ComponentType<{ className?: string }> }
> = {
  hotel: { labelEn: "Hotel", labelZh: "酒店", icon: Hotel },
  flight: { labelEn: "Flight", labelZh: "机票", icon: Plane },
  train: { labelEn: "Train", labelZh: "火车票", icon: Train },
  ticket: { labelEn: "Ticket", labelZh: "门票", icon: Ticket },
  dining: { labelEn: "Dining / Slots", labelZh: "订餐/放位", icon: Utensils },
  custom: { labelEn: "Web Page", labelZh: "自定义网页", icon: Globe },
};

const PLATFORM_STYLE: Record<string, { bg: string; fg: string; short: string; label: string }> = {
  booking: { bg: "#1E4E79", fg: "#FFFFFF", short: "B.", label: "Booking" },
  trip: { bg: "#3B6FB6", fg: "#FFFFFF", short: "T", label: "Trip.com" },
  agoda: { bg: "#C95B48", fg: "#FFFFFF", short: "a", label: "Agoda" },
  ctrip: { bg: "#2B80A8", fg: "#FFFFFF", short: "C", label: "携程" },
  fliggy: { bg: "#E09F3E", fg: "#2C2621", short: "F", label: "飞猪" },
  qunar: { bg: "#00AFC7", fg: "#FFFFFF", short: "Q", label: "去哪儿" },
  tongcheng: { bg: "#3D9A6B", fg: "#FFFFFF", short: "同", label: "同程" },
  meituan: { bg: "#E8B931", fg: "#2C2621", short: "美", label: "美团" },
  google_flights: { bg: "#2F6F5E", fg: "#FFFFFF", short: "G", label: "Google Flights" },
  expedia: { bg: "#243B6B", fg: "#FFFFFF", short: "E", label: "Expedia" },
  hotels: { bg: "#B83B3B", fg: "#FFFFFF", short: "H", label: "Hotels.com" },
  skyscanner: { bg: "#0770E3", fg: "#FFFFFF", short: "S", label: "Skyscanner" },
  klook: { bg: "#D97736", fg: "#FFFFFF", short: "K", label: "Klook" },
  train_12306: { bg: "#3C8063", fg: "#FFFFFF", short: "R", label: "12306" },
  airline_official: { bg: "#4D5D75", fg: "#FFFFFF", short: "航", label: "航司官网" },
  hotel_official: { bg: "#6B5644", fg: "#FFFFFF", short: "官", label: "酒店官网" },
  official: { bg: "#5C4D40", fg: "#FFFFFF", short: "O", label: "Official" },
};

function summarizeHiddenFilters(w: PriceWatch, lang: AppLang): string {
  const isZh = lang === "zh";
  const extra = (w.extra_params || {}) as Record<string, unknown>;
  const parts: string[] = [];

  if (w.category === "hotel") {
    const adults = typeof extra.adults === "number" ? extra.adults : null;
    const children = typeof extra.children === "number" ? extra.children : 0;
    const rooms = typeof extra.rooms === "number" ? extra.rooms : null;
    if (adults || rooms || children) {
      if (isZh) {
        let occ = `${adults ?? 2}人`;
        if (children > 0) occ += `${children}童`;
        occ += `${rooms ?? 1}间`;
        parts.push(occ);
      } else {
        let occ = `${adults ?? 2}A`;
        if (children > 0) occ += ` ${children}C`;
        occ += ` · ${rooms ?? 1}R`;
        parts.push(occ);
      }
    }
    if (extra.breakfast === true) parts.push(isZh ? "含早" : "Breakfast incl.");
    else if (extra.breakfast === false) parts.push(isZh ? "不含早" : "Room only");
    if (extra.free_cancellation === true) parts.push(isZh ? "免费取消" : "Free cancel");
    if (typeof extra.room_keyword === "string" && extra.room_keyword.trim()) {
      parts.push(`${isZh ? "房型" : "Room"}:${extra.room_keyword.trim()}`);
    }
    const mode = String(extra.price_mode || "total_tax_included");
    parts.push(
      mode === "per_night"
        ? isZh ? "含税每晚" : "Tax incl./night"
        : isZh ? "含税总价" : "All-in total"
    );
  } else if (w.category === "flight") {
    const adults = typeof extra.adults === "number" ? extra.adults : 1;
    const children = typeof extra.children === "number" ? extra.children : 0;
    const infants = typeof extra.infants === "number" ? extra.infants : 0;
    if (adults > 1 || children > 0 || infants > 0) {
      parts.push(
        isZh
          ? `${adults}成人${children ? `${children}童` : ""}${infants ? `${infants}婴` : ""}`
          : `${adults}A${children ? ` ${children}C` : ""}${infants ? ` ${infants}I` : ""}`
      );
    }
    const seatMap: Record<string, [string, string]> = {
      premium_economy: ["Prem. Econ", "超经"],
      business: ["Business", "商务舱"],
      first: ["First", "头等舱"],
    };
    const seatPair = seatMap[String(extra.seat || "").toLowerCase()];
    if (seatPair) parts.push(isZh ? seatPair[1] : seatPair[0]);
    if (extra.max_stops === 0 || extra.non_stop === true) parts.push(isZh ? "直飞" : "Nonstop");
    else if (typeof extra.max_stops === "number") parts.push(isZh ? `≤${extra.max_stops}转` : `≤${extra.max_stops} stop`);
    if (typeof extra.checked_bags === "number" && extra.checked_bags > 0) {
      parts.push(isZh ? `含${extra.checked_bags}托运` : `${extra.checked_bags} checked bag`);
    } else if (typeof extra.carry_on_bags === "number" && extra.carry_on_bags > 0) {
      parts.push(isZh ? "含登机箱" : "Carry-on incl.");
    }
    if (extra.exclude_basic_economy !== false) parts.push(isZh ? "排除基础经济舱" : "No Basic Econ");
    if (typeof extra.departure_time_window === "string" && extra.departure_time_window.trim()) {
      parts.push(`${isZh ? "起飞" : "Dep "}${extra.departure_time_window.trim()}`);
    }
    parts.push(isZh ? "含税总价" : "All-in total");
  }

  if (typeof extra.active_until === "string" && extra.active_until.trim()) {
    parts.push(`${isZh ? "监控至" : "Until"} ${extra.active_until.trim()}`);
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
  return <PriceTrendSvgChart watch={watch} compact={compact} />;
}

export default function PriceRadarPanel({
  tripId,
  days,
  watches,
  providers,
  isSnapshotMode = false,
  isOffline = false,
  onRefresh,
}: Props) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const readOnlyRadar = isSnapshotMode || isOffline;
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
    watch_keyword: "Sold Out,Fully Booked,满席,售罄",
    trigger_when: "disappears" as "appears" | "disappears" | "changed",
    currency: lang === "zh" ? "CNY" : "USD",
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
      if (res.status === "agent_browser_required") {
        setCheckFeedback(
          t(
            "🔍 Live browser verification mode: ask your assistant in chat to check this watch, or send an App price screenshot.",
            "🔍 实时浏览核验模式：请在聊天里让助手查价，或直接发送手机 App 价格截图给助手录入。"
          )
        );
      } else {
        setCheckFeedback(
          `${res.status === "ok" ? "✅" : "⚠️"} ${res.message}${
            res.status === "ok" && res.platform && !res.state_text ? `（${res.platform}）` : ""
          }`
        );
      }
      await onRefresh();
    } catch (err) {
      setCheckFeedback(`⚠️ ${t("Check failed", "查价失败")}: ${(err as Error).message}`);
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
      setCheckFeedback(`⚠️ ${t("Failed to create watch", "新建监控失败")}: ${(err as Error).message}`);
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
      setCheckFeedback(t("✅ Source & target URL updated", "✅ 已更新数据源与目标链接"));
      await onRefresh();
    } catch (err) {
      setCheckFeedback(`⚠️ ${t("Failed to update source", "更新数据源失败")}: ${(err as Error).message}`);
    }
  };

  const renderDetailBody = (w: PriceWatch, compact: boolean) => {
    const isAvail = w.watch_mode === "availability";
    const directUrl = w.booking_url || w.last_platform_url || w.lowest_platform_url || w.target_url;
    const platLabel = w.last_platform || w.lowest_platform || t("Target page", "目标页面");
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
                  ? w.trigger_when === "appears"
                    ? t(`Slot watch · Alert when "${w.watch_keyword}" appears`, `预约放位监控 · 出现「${w.watch_keyword}」提醒`)
                    : w.trigger_when === "disappears"
                      ? t(`Slot watch · Alert when "${w.watch_keyword}" disappears`, `预约放位监控 · 「${w.watch_keyword}」消失时提醒`)
                      : t("Slot watch · Alert on text change", "预约放位监控 · 区域文本变动提醒")
                  : t(
                      "Points show the lowest platform per check · Minor changes surface in Agent chat; major drops push immediately",
                      "节点显示当次最低价平台 · 小变动交由 Agent 提示，大降价/跌破目标价直推"
                    )}
              </p>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 shrink-0">
            {!readOnlyRadar && (
              <button
                type="button"
                onClick={() => (editingSourceId === w.id ? setEditingSourceId(null) : openEditSource(w))}
                className="inline-flex items-center gap-1 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3 py-1.5 text-xs font-semibold text-[#5C4D40] hover:bg-[#F3ECE1] cursor-pointer"
              >
                <Settings2 className="h-3.5 w-3.5" />
                {t("Source", "数据源")}
              </button>
            )}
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
                {isAvail ? t("Open Booking Page", "前往预约页") : t(`Book Lowest (${platLabel})`, `打开最低价（${platLabel}）`)}
                <ExternalLink className="h-3.5 w-3.5" />
              </a>
            )}
          </div>
        </div>

        {w.last_error && (
          <div className="rounded-xl border border-[#F0D9B5] bg-[#FDF7EB] px-3 py-2 text-xs text-[#8A5212]">
            ⚠️ {t("Last check note: ", "上次查价提示：")}{w.last_error}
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
                  {p.is_custom ? t("[Custom] ", "[自定义] ") : ""}
                  {p.name}
                </option>
              ))}
            </select>
            {isAvail ? (
              <input
                placeholder={t("Keywords (comma-separated)", "监测关键词（逗号分隔）")}
                value={sourceDraft.watch_keyword}
                onChange={(e) => setSourceDraft({ ...sourceDraft, watch_keyword: e.target.value })}
                className="rounded-lg border border-[#DFD4C5] bg-white px-2.5 py-1.5"
              />
            ) : (
              <input
                type="number"
                placeholder={t("Target price (optional)", "目标心理价（可选）")}
                value={sourceDraft.target_price}
                onChange={(e) => setSourceDraft({ ...sourceDraft, target_price: e.target.value })}
                className="rounded-lg border border-[#DFD4C5] bg-white px-2.5 py-1.5"
              />
            )}
            <input
              placeholder={t("Target web URL", "目标网页链接 URL")}
              value={sourceDraft.target_url}
              onChange={(e) => setSourceDraft({ ...sourceDraft, target_url: e.target.value })}
              className="sm:col-span-2 rounded-lg border border-[#DFD4C5] bg-white px-2.5 py-1.5"
            />
            <input
              placeholder={t("CSS selector or regex:... (optional)", "CSS 选择器或 regex:正则（可选）")}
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
                {t("Cancel", "取消")}
              </button>
              <button
                type="submit"
                className="rounded-lg bg-[#2F6F5E] px-3.5 py-1.5 font-semibold text-white cursor-pointer"
              >
                {t("Save", "保存")}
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
                {w.is_available
                  ? t("🎉 Availability Detected", "🎉 检测到可预约放位")
                  : t("⏳ No slots yet—watching in background", "⏳ 暂未放位，后台持续盯守中")}
              </div>
              <p className="mt-1 opacity-90">
                {w.last_state_text || t("Click Check Now to fetch live page status.", "点击「立即巡检」获取实时页面状态。")}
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
                <div className="text-[11px] font-medium text-[#8E8071]">
                  {t("Latest Cross-Platform Quotes (Click to Book)", "当次各平台比价（点击直达）")}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {platformQuotes.map((q, idx) => {
                    const st = PLATFORM_STYLE[q.platform_code] || PLATFORM_STYLE.official;
                    const isOk = q.status === "ok" && q.price !== null;
                    const statusLabel =
                      q.status === "login_required"
                        ? t("Login req.", "需登录看价")
                        : q.status === "sold_out"
                        ? t("Sold out", "条件售罄")
                        : q.status === "verification_required"
                        ? t("Verify req.", "需验证")
                        : q.status === "unavailable"
                        ? t("Unavailable", "暂不可直连")
                        : t("No quote", "未出价");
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
                            {t("Best", "最低")}
                          </span>
                        )}
                        {isOk && q.member_tier && (
                          <span className="rounded bg-[#EFE7DB] px-1 py-0.2 text-[9px] font-semibold text-[#5C4D40]">
                            {q.member_tier}
                          </span>
                        )}
                        {isOk && q.source_type === "app_screenshot" && (
                          <span className="rounded bg-[#F3ECE1] px-1 py-0.2 text-[9px] font-semibold text-[#786D62]">
                            {t("App", "App截图")}
                          </span>
                        )}
                        {isOk && q.math_verified && (
                          <span className="rounded bg-[#EBF5F0] px-1 py-0.2 text-[9px] font-semibold text-[#2F6F5E]">
                            {t("Tax verified", "含税核验")}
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
                <span className="text-[#A89B8D]">{t("Sources:", "节点平台：")}</span>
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
      <div className="rounded-2xl border border-[#E8DFD1] bg-white p-3.5 sm:p-4 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
        <div className="flex flex-col gap-2 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between">
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5 sm:flex-wrap sm:overflow-visible sm:pb-0">
            {(
              [
                { id: "all", label: t(`All (${watches.length})`, `全部 (${watches.length})`) },
                { id: "hotel", label: t("Hotels", "酒店") },
                { id: "flight", label: t("Flights", "机票") },
                { id: "train", label: t("Trains", "火车票") },
                { id: "ticket", label: t("Tickets", "门票") },
                { id: "availability", label: t("Dining / Slots", "订餐/放位") },
              ] as const
            ).map((cat) => (
              <button
                key={cat.id}
                onClick={() => setCatFilter(cat.id)}
                className={`shrink-0 rounded-xl px-3 py-1.5 text-xs font-semibold transition cursor-pointer ${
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
              className="shrink-0 ml-0.5 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-2.5 py-1.5 text-xs font-semibold text-[#2C2621] focus:border-[#C96A3B] focus:outline-none cursor-pointer"
            >
              <option value="all">{t("Day: All", "按天筛选：全部")}</option>
              {days.map((d) => (
                <option key={d.id} value={String(d.day_number)}>
                  {t(`Day ${d.day_number} only`, `仅看 Day ${d.day_number}`)}
                </option>
              ))}
            </select>
          </div>

          {readOnlyRadar ? (
            <span className="inline-flex items-center gap-1 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3 py-1.5 text-[11px] font-medium text-[#786D62]">
              {t("Offline view · Refresh or manage watches in chat when online", "离线查看模式 · 联网后可在对话中刷新或增删监控")}
            </span>
          ) : (
            <button
              onClick={() => setShowAddForm((v) => !v)}
              className="inline-flex items-center gap-1.5 rounded-xl bg-[#C96A3B] px-3.5 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] transition cursor-pointer"
            >
              <Plus className="h-3.5 w-3.5" />
              {t("Add Watch", "添加监控")}
            </button>
          )}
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
              <span className="text-xs font-bold text-[#6B5F54]">{t("Mode:", "监控模式：")}</span>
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
                {t("Price Monitor (Hotels / Flights / Tickets)", "价格监控（酒店/机票/车票/门票）")}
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
                {t("Availability / Slot Drop (Dining / Timed Tickets)", "预约/放位监控（餐厅/限量门票）")}
              </button>
            </div>

            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
              <input
                required
                placeholder={
                  newWatch.watch_mode === "availability"
                    ? t("Name (e.g. Restaurant or timed ticket slot)", "名称（如 热门餐厅或限量门票预约放位）")
                    : t("Target (e.g. Hotel name / Origin -> Destination)", "标的（如 酒店全名 / 出发机场 -> 到达机场）")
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
                <option value="hotel">{t("Hotel", "酒店")}</option>
                <option value="flight">{t("Flight", "机票")}</option>
                <option value="train">{t("Train", "火车票")}</option>
                <option value="ticket">{t("Ticket", "门票")}</option>
                <option value="dining">{t("Dining / Slots", "订餐/预约")}</option>
                <option value="custom">{t("Custom Web Page", "自定义网页")}</option>
              </select>
              <select
                value={newWatch.day_number}
                onChange={(e) => setNewWatch({ ...newWatch, day_number: Number(e.target.value) })}
                className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
              >
                {days.map((d) => (
                  <option key={d.id} value={d.day_number}>
                    {t(`Bind Day ${d.day_number}`, `绑定 Day ${d.day_number}`)}
                  </option>
                ))}
              </select>

              {newWatch.watch_mode === "availability" ? (
                <>
                  <input
                    required
                    placeholder={t("Booking / ticket drop URL", "预约页 / 放票官网链接 URL")}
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
                    <option value="disappears">{t("Alert when Sold Out keyword disappears", "满席/售罄词消失时提醒")}</option>
                    <option value="appears">{t("Alert when Available keyword appears", "出现可预约词时提醒")}</option>
                    <option value="changed">{t("Alert when page section changes", "监测区域文字变动时提醒")}</option>
                  </select>
                  <input
                    placeholder={t("Keywords (e.g. Sold Out, Fully Booked)", "关键词（如 满席,Sold Out）")}
                    value={newWatch.watch_keyword}
                    onChange={(e) => setNewWatch({ ...newWatch, watch_keyword: e.target.value })}
                    className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                </>
              ) : (
                <>
                  <input
                    placeholder={t("Target URL (optional for flights if airport codes are given)", "目标网页链接 URL（机票可留空，填机场码即可）")}
                    value={newWatch.target_url}
                    onChange={(e) => setNewWatch({ ...newWatch, target_url: e.target.value })}
                    className="sm:col-span-2 rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                  <input
                    placeholder={t("City / Route (e.g. JFK -> LHR)", "城市/航线（如 SHA -> SIN）")}
                    value={newWatch.city_or_route}
                    onChange={(e) => setNewWatch({ ...newWatch, city_or_route: e.target.value })}
                    className="rounded-lg border border-[#DFD4C5] bg-white px-3 py-2 text-xs"
                  />
                  <input
                    type="number"
                    placeholder={t("Target price", "目标心理价")}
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
                    placeholder={t("CSS selector or regex:... (optional)", "CSS 选择器或 regex:正则（可选）")}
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
                    {p.is_custom ? t("[Custom] ", "[自定义] ") : ""}
                    {p.name}
                  </option>
                ))}
              </select>
              <input
                type="number"
                min={15}
                placeholder={t("Interval (min)", "检查间隔(分钟)")}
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
                  {t("Cancel", "取消")}
                </button>
                <button
                  type="submit"
                  className="rounded-lg bg-[#C96A3B] px-4 py-1.5 text-xs font-semibold text-white cursor-pointer"
                >
                  {t("Save", "保存")}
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
            const catMeta = CATEGORY_META[w.category];
            const Icon = catMeta?.icon || Radar;
            const catLabel = catMeta ? (lang === "zh" ? catMeta.labelZh : catMeta.labelEn) : w.category;
            const isSelectedDesktop = activeWatch?.id === w.id;
            const isExpandedMobile = expandedMobileId === w.id;
            const isAvailMode = w.watch_mode === "availability";
            const hasBug = !isAvailMode && w.snapshots.some((s) => s.is_anomaly);
            const trend = getPriceTrend(w);
            const platStyle = PLATFORM_STYLE[w.last_platform_code || "official"] || PLATFORM_STYLE.official;
            const filterSummary = !isAvailMode ? summarizeHiddenFilters(w, lang) : "";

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
                        {catLabel}
                      </span>
                      {w.day_number && (
                        <span className="rounded-md bg-[#FBF8F3] border border-[#EFE7DB] px-1.5 py-0.5 text-[10px] font-semibold text-[#786D62]">
                          Day {w.day_number}
                        </span>
                      )}
                      {!isAvailMode && (w.extra_params?.region === "domestic" || w.extra_params?.region === "intl") && (
                        <span className="rounded-md bg-[#FBF8F3] border border-[#EFE7DB] px-1.5 py-0.5 text-[10px] font-semibold text-[#6B5F54]">
                          {w.extra_params?.region === "domestic" ? t("Domestic", "国内") : t("Intl", "国际")}
                        </span>
                      )}
                      {hasBug && (
                        <span className="inline-flex items-center gap-0.5 rounded-md bg-[#FDF0E9] px-1.5 py-0.5 text-[10px] font-bold text-[#C96A3B]">
                          <Flame className="h-3 w-3" />
                          {t("Big Drop", "曾现大跳水")}
                        </span>
                      )}
                      {w.status === "paused_verification" && (
                        <span className="inline-flex items-center gap-0.5 rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">
                          <AlertTriangle className="h-3 w-3" />
                          {t("Verify Req.", "需验证")}
                        </span>
                      )}
                      {w.status === "sold_out" && (
                        <span className="inline-flex items-center gap-0.5 rounded-md bg-amber-50 border border-amber-200 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">
                          <AlertTriangle className="h-3 w-3" />
                          {t("Sold Out", "条件房型暂售罄")}
                        </span>
                      )}
                      {w.status === "expired" && (
                        <span className="inline-flex items-center gap-0.5 rounded-md bg-[#F3ECE1] px-1.5 py-0.5 text-[10px] font-semibold text-[#786D62]">
                          {t("Expired", "已到期停用")}
                        </span>
                      )}
                    </div>
                    <h4 className="mt-1.5 font-bold text-sm text-[#2C2621] truncate">{w.name}</h4>
                    <p className="mt-0.5 text-xs text-[#786D62] truncate">
                      {isAvailMode
                        ? w.last_state_text || t(`Watching: ${w.watch_keyword || "page change"}`, `监测：${w.watch_keyword || "网页变动"}`)
                        : `${w.check_in ? `${w.check_in}${w.check_out ? ` ~ ${w.check_out}` : ""}` : t("Dates flexible", "未定日期")}${
                            w.room_or_cabin ? ` · ${w.room_or_cabin}` : ""
                          }`}
                    </p>
                    {filterSummary && (
                      <p className="mt-0.5 text-[11px] text-[#8E8071] truncate">
                        {filterSummary}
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
                            {t("Available", "已放位")}
                          </>
                        ) : (
                          <>
                            <Clock className="h-3.5 w-3.5" />
                            {t("Watching", "盯守中")}
                          </>
                        )}
                      </span>
                    ) : (
                      <>
                        <div className="flex items-baseline justify-end gap-1.5 tabular-nums">
                          {trend && trend.direction === "down" && (
                            <span
                              title={t(`Down ${Math.abs(trend.diff).toLocaleString()} ${w.currency} vs previous`, `较上次下降 ${Math.abs(trend.diff).toLocaleString()} ${w.currency}`)}
                              className="inline-flex items-center gap-0.5 rounded-full bg-[#EBF5F0] px-1.5 py-0.5 text-[10px] font-bold text-[#2F6F5E]"
                            >
                              <TrendingDown className="h-3 w-3 stroke-[2.2]" />
                              {trend.pct > 0 ? `-${trend.pct}%` : ""}
                            </span>
                          )}
                          {trend && trend.direction === "up" && (
                            <span
                              title={t(`Up ${Math.abs(trend.diff).toLocaleString()} ${w.currency} vs previous`, `较上次上涨 ${Math.abs(trend.diff).toLocaleString()} ${w.currency}`)}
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
                            {t(`${w.last_platform} lowest`, `${w.last_platform} 最低`)}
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
                      ? t(`Every ${w.interval_minutes} min`, `每 ${w.interval_minutes} 分钟巡检`)
                      : `${t("All-time low: ", "历史最低：")}${w.lowest_price ? `${w.lowest_price.toLocaleString()} ${w.currency}` : "--"}${
                          w.target_price ? ` · ${t("Target", "目标")} ${w.target_price}` : ""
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
                          {t("Hide", "收起")}
                          <ChevronUp className="h-3 w-3" />
                        </>
                      ) : (
                        <>
                          {isAvailMode ? t("Details", "详情") : t("Chart", "曲线")}
                          <ChevronDown className="h-3 w-3" />
                        </>
                      )}
                    </button>

                    {!readOnlyRadar && (
                      <>
                        <button
                          onClick={() => handleCheckNow(w.id)}
                          disabled={checkingId === w.id}
                          className="inline-flex items-center gap-1 rounded-lg bg-[#FBF8F3] border border-[#E8DFD1] px-2 py-1 font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer disabled:opacity-50"
                        >
                          <RefreshCw className={`h-3 w-3 ${checkingId === w.id ? "animate-spin" : ""}`} />
                          {checkingId === w.id
                            ? t("Checking", "查询中")
                            : isAvailMode
                              ? t("Check Slot", "立即巡检")
                              : t("Check Now", "立即查价")}
                        </button>

                        <button
                          onClick={async () => {
                            try {
                              await api.deleteWatch(w.id);
                              if (selectedWatchId === w.id) setSelectedWatchId(null);
                              if (expandedMobileId === w.id) setExpandedMobileId(null);
                              await onRefresh();
                            } catch (err) {
                              setCheckFeedback(`⚠️ ${t("Delete failed", "删除监控失败")}: ${(err as Error).message}`);
                            }
                          }}
                          className="p-0.5 text-[#C7B9A8] hover:text-[#C96A3B] cursor-pointer"
                          title={t("Delete watch", "删除监控")}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </>
                    )}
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
              {readOnlyRadar
                ? t(
                    "No watches yet. When online, ask in chat to track hotels, flights, or timed reservations.",
                    "暂无监控项，联网后可在对话中添加酒店、机票或放位监控。"
                  )
                : t(
                    "No watches yet. Ask in chat to track hotels, flights, or slot drops, or add one manually above.",
                    "暂无监控项，可在对话中添加酒店、机票或放位监控，或点击右上角手动添加。"
                  )}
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
              {t(
                "Select a watch on the left, or add hotel, flight, or slot alerts in chat.",
                "选择左侧监控项，或在对话中添加机票、酒店与预约监控。"
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
