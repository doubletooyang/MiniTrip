"use client";

import React, { useEffect, useMemo, useState } from "react";
import type { PriceWatch } from "@/lib/api";
import { tr, useAppLang } from "@/lib/i18n";

const PLATFORM_BADGE: Record<string, { bg: string; fg: string; short: string }> = {
  booking: { bg: "#1E4E79", fg: "#FFFFFF", short: "B." },
  trip: { bg: "#3B6FB6", fg: "#FFFFFF", short: "T" },
  agoda: { bg: "#C95B48", fg: "#FFFFFF", short: "a" },
  ctrip: { bg: "#2B80A8", fg: "#FFFFFF", short: "携" },
  fliggy: { bg: "#E09F3E", fg: "#2C2621", short: "飞" },
  google_flights: { bg: "#2F6F5E", fg: "#FFFFFF", short: "G" },
  klook: { bg: "#D97736", fg: "#FFFFFF", short: "K" },
  train_12306: { bg: "#3C8063", fg: "#FFFFFF", short: "铁" },
  official: { bg: "#5C4D40", fg: "#FFFFFF", short: "官" },
};

const DONUT_COLORS = [
  "#C96A3B",
  "#2F6F5E",
  "#E09F3E",
  "#3B6FB6",
  "#9E6B52",
  "#6A8D73",
  "#A89B8D",
];

function fmtShortDate(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(5, 16);
  return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, "0")}:${String(
    d.getMinutes()
  ).padStart(2, "0")}`;
}

function fmtCompactPrice(v: number): string {
  if (!Number.isFinite(v)) return "0";
  if (Math.abs(v) >= 100000) return `${(v / 1000).toFixed(0)}k`;
  return Math.round(v).toLocaleString();
}

export function PriceTrendSvgChart({
  watch,
  compact = false,
}: {
  watch: PriceWatch;
  compact?: boolean;
}) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const snapshots = watch.snapshots || [];
  const [activeIdx, setActiveIdx] = useState<number | null>(null);

  useEffect(() => {
    setActiveIdx(null);
  }, [watch.id, snapshots.length]);

  const geom = useMemo(() => {
    const validSnaps = snapshots.filter((s) => Number.isFinite(Number(s.price)));
    if (validSnaps.length === 0) return null;
    const W = 560;
    const H = compact ? 210 : 270;
    const padL = 56;
    const padR = 20;
    const padT = 26;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const vals = validSnaps.map((s) => Number(s.price));
    if (watch.target_price != null && Number.isFinite(watch.target_price) && watch.target_price > 0) {
      vals.push(watch.target_price);
    }
    if (watch.typical_low != null && Number.isFinite(watch.typical_low) && watch.typical_low > 0) {
      vals.push(watch.typical_low);
    }
    if (watch.typical_high != null && Number.isFinite(watch.typical_high) && watch.typical_high > 0) {
      vals.push(watch.typical_high);
    }

    const rawMin = Math.min(...vals);
    const rawMax = Math.max(...vals);
    const span = Math.max(rawMax - rawMin, rawMax * 0.08, 1);
    const yMin = Math.max(0, rawMin - span * 0.14);
    const yMax = rawMax + span * 0.14;

    const xAt = (i: number) =>
      validSnaps.length === 1 ? padL + plotW / 2 : padL + (i / (validSnaps.length - 1)) * plotW;
    const yAt = (v: number) => padT + plotH - ((v - yMin) / Math.max(yMax - yMin, 1e-6)) * plotH;

    const pts = validSnaps.map((s, i) => ({
      x: xAt(i),
      y: yAt(Number(s.price)),
      snap: s,
      label: fmtShortDate(s.captured_at),
      badge: PLATFORM_BADGE[s.platform_code || "official"] || PLATFORM_BADGE.official,
    }));

    // Smooth cubic path
    let lineD = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
    for (let i = 1; i < pts.length; i++) {
      const prev = pts[i - 1];
      const cur = pts[i];
      const cx = ((prev.x + cur.x) / 2).toFixed(1);
      lineD += ` C ${cx} ${prev.y.toFixed(1)}, ${cx} ${cur.y.toFixed(1)}, ${cur.x.toFixed(1)} ${cur.y.toFixed(1)}`;
    }
    const baseY = padT + plotH;
    const areaD =
      pts.length >= 2
        ? `${lineD} L ${pts[pts.length - 1].x.toFixed(1)} ${baseY.toFixed(1)} L ${pts[0].x.toFixed(1)} ${baseY.toFixed(1)} Z`
        : "";

    const ticks = [0, 0.33, 0.66, 1].map((t) => {
      const val = yMin + (yMax - yMin) * t;
      return { val, y: yAt(val) };
    });

    const xLabelIdxs =
      pts.length <= 4
        ? pts.map((_, i) => i)
        : [0, Math.floor((pts.length - 1) / 2), pts.length - 1];

    const targetY =
      watch.target_price && watch.target_price > 0 ? yAt(watch.target_price) : null;
    const bandTopY =
      watch.typical_low && watch.typical_high ? yAt(watch.typical_high) : null;
    const bandBotY =
      watch.typical_low && watch.typical_high ? yAt(watch.typical_low) : null;

    return {
      W,
      H,
      padL,
      padR,
      padT,
      padB,
      plotW,
      plotH,
      pts,
      lineD,
      areaD,
      ticks,
      xLabelIdxs,
      targetY,
      bandTopY,
      bandBotY,
    };
  }, [snapshots, watch.target_price, watch.typical_low, watch.typical_high, compact]);

  if (!geom) {
    return (
      <div className="mt-3 rounded-xl border border-dashed border-[#E8DFD1] bg-[#FDFBF7] py-10 text-center text-xs text-[#786D62]">
        {t("No price history yet. Click Check Now to record live quotes.", "暂无历史采样点，点击「立即查价」开始记录真实价格走势。")}
      </div>
    );
  }

  const gradId = `mt-grad-${watch.id}-${compact ? "c" : "f"}`;
  const shownIdx = activeIdx !== null && activeIdx < geom.pts.length ? activeIdx : null;
  const activePt = shownIdx !== null ? geom.pts[shownIdx] : null;
  const badgeR = compact ? 9 : 11;

  return (
    <div className="mt-2.5 w-full select-none">
      {/* Interactive header tooltip bar (zero overflow on mobile screens) */}
      <div className="mb-1.5 flex min-h-[26px] flex-wrap items-center justify-between gap-1.5 rounded-lg bg-[#FBF8F3] px-2.5 py-1 text-[11px] border border-[#EFE7DB]">
        {activePt ? (
          <>
            <span className="font-semibold text-[#2C2621]">
              {activePt.label} ·{" "}
              <span className="text-[#C96A3B] tabular-nums">
                {activePt.snap.price.toLocaleString()} {activePt.snap.currency}
              </span>
            </span>
            <span className="text-[#6B5F54] truncate max-w-[240px]">
              {activePt.snap.source_platform || "OTA"}
              {activePt.snap.note ? ` · ${activePt.snap.note}` : ""}
            </span>
          </>
        ) : (
          <>
            <span className="text-[#786D62]">
              {t(
                `${geom.pts.length} snapshots · Tap or hover points for quote details`,
                `共 ${geom.pts.length} 个采样点 · 轻点或悬停查看各次报价详情`
              )}
            </span>
            {watch.target_price ? (
              <span className="font-semibold text-[#2F6F5E] tabular-nums">
                {t("Target", "目标")} ≤ {watch.target_price.toLocaleString()} {watch.currency}
              </span>
            ) : null}
          </>
        )}
      </div>

      <svg
        viewBox={`0 0 ${geom.W} ${geom.H}`}
        className="w-full h-auto overflow-visible"
        role="img"
        aria-label={t(`${watch.name} price trend`, `${watch.name} 价格走势图`)}
        onMouseLeave={() => setActiveIdx(null)}
      >
        <defs>
          <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#C96A3B" stopOpacity="0.18" />
            <stop offset="100%" stopColor="#C96A3B" stopOpacity="0.01" />
          </linearGradient>
        </defs>

        {/* Typical price band */}
        {geom.bandTopY !== null && geom.bandBotY !== null && (
          <g>
            <rect
              x={geom.padL}
              y={Math.min(geom.bandTopY, geom.bandBotY)}
              width={geom.plotW}
              height={Math.max(4, Math.abs(geom.bandBotY - geom.bandTopY))}
              fill="rgba(47, 111, 94, 0.07)"
              rx={4}
            />
            <text
              x={geom.padL + geom.plotW - 4}
              y={Math.min(geom.bandTopY, geom.bandBotY) + 12}
              textAnchor="end"
              fontSize="10"
              fill="#2F6F5E"
              opacity="0.85"
            >
              {t("Typical", "常见价带")} {fmtCompactPrice(watch.typical_low || 0)}~{fmtCompactPrice(watch.typical_high || 0)}
            </text>
          </g>
        )}

        {/* Horizontal gridlines & Y labels */}
        {geom.ticks.map((tk, i) => (
          <g key={i}>
            <line
              x1={geom.padL}
              y1={tk.y}
              x2={geom.padL + geom.plotW}
              y2={tk.y}
              stroke="#F1EAE0"
              strokeWidth="1"
            />
            <text
              x={geom.padL - 8}
              y={tk.y + 3.5}
              textAnchor="end"
              fontSize="10"
              fill="#8C7E70"
            >
              {fmtCompactPrice(tk.val)}
            </text>
          </g>
        ))}

        {/* Target price dashed reference line */}
        {geom.targetY !== null && (
          <g>
            <line
              x1={geom.padL}
              y1={geom.targetY}
              x2={geom.padL + geom.plotW}
              y2={geom.targetY}
              stroke="#2F6F5E"
              strokeWidth="1.5"
              strokeDasharray="5 4"
            />
            <rect
              x={geom.padL + 6}
              y={geom.targetY - 17}
              width="92"
              height="15"
              rx="4"
              fill="rgba(255,255,255,0.92)"
            />
            <text
              x={geom.padL + 10}
              y={geom.targetY - 6}
              fontSize="10"
              fontWeight="600"
              fill="#2F6F5E"
            >
              {t("Target", "目标")} {fmtCompactPrice(watch.target_price || 0)} {watch.currency}
            </text>
          </g>
        )}

        {/* Area & Line */}
        {geom.areaD && <path d={geom.areaD} fill={`url(#${gradId})`} />}
        {geom.pts.length >= 2 && (
          <path
            d={geom.lineD}
            fill="none"
            stroke="#6E5A4B"
            strokeWidth="2.2"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        )}

        {/* Active vertical crosshair */}
        {activePt && (
          <line
            x1={activePt.x}
            y1={geom.padT}
            x2={activePt.x}
            y2={geom.padT + geom.plotH}
            stroke="#C96A3B"
            strokeWidth="1"
            strokeDasharray="3 3"
            opacity="0.7"
          />
        )}

        {/* Platform badges & interactive hit targets */}
        {geom.pts.map((pt, idx) => {
          const isSelected = shownIdx === idx;
          const r = pt.snap.is_anomaly ? badgeR + 2 : isSelected ? badgeR + 1.5 : badgeR;
          return (
            <g
              key={pt.snap.id ?? idx}
              className="cursor-pointer"
              onMouseEnter={() => setActiveIdx(idx)}
              onClick={() => setActiveIdx((prev) => (prev === idx ? null : idx))}
            >
              <circle cx={pt.x} cy={pt.y} r={r + 8} fill="transparent" />
              <circle
                cx={pt.x}
                cy={pt.y}
                r={r}
                fill={pt.badge.bg}
                stroke={pt.snap.is_anomaly || isSelected ? "#C96A3B" : "#FBF8F3"}
                strokeWidth={pt.snap.is_anomaly || isSelected ? 2.5 : 1.8}
              />
              <text
                x={pt.x}
                y={pt.y + 3.5}
                textAnchor="middle"
                fontSize={compact ? "8.5" : "9.5"}
                fontWeight="800"
                fill={pt.badge.fg}
              >
                {pt.badge.short}
              </text>
            </g>
          );
        })}

        {/* X-axis labels */}
        {geom.xLabelIdxs.map((idx) => {
          const pt = geom.pts[idx];
          if (!pt) return null;
          const anchor =
            idx === 0 && geom.pts.length > 1
              ? "start"
              : idx === geom.pts.length - 1 && geom.pts.length > 1
                ? "end"
                : "middle";
          return (
            <text
              key={idx}
              x={pt.x}
              y={geom.H - 8}
              textAnchor={anchor}
              fontSize="10"
              fill="#8C7E70"
            >
              {pt.label}
            </text>
          );
        })}
      </svg>
    </div>
  );
}

export function CategoryDonutSvgChart({
  items,
  currency,
}: {
  items: Array<{ name: string; value: number }>;
  currency: string;
}) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const [activeIdx, setActiveIdx] = useState<number | null>(null);

  useEffect(() => {
    setActiveIdx(null);
  }, [currency, items.length]);

  const slices = useMemo(() => {
    const clean = items.filter((it) => Number.isFinite(it.value) && it.value > 0);
    const total = clean.reduce((acc, it) => acc + it.value, 0);
    if (total <= 0) return { total: 0, arcs: [] };

    const radius = 58;
    const circumference = 2 * Math.PI * radius;
    let offset = 0;

    const arcs = clean.map((it, idx) => {
      const frac = it.value / total;
      const rawArc = frac * circumference;
      const gap = clean.length > 1 ? 2.5 : 0;
      const len = Math.max(Math.min(2, rawArc), rawArc - gap);
      const arc = {
        name: it.name,
        value: it.value,
        pct: Math.round(frac * 1000) / 10,
        color: DONUT_COLORS[idx % DONUT_COLORS.length],
        dasharray: `${len.toFixed(2)} ${(circumference - len).toFixed(2)}`,
        dashoffset: (-offset).toFixed(2),
      };
      offset += rawArc;
      return arc;
    });
    return { total, arcs };
  }, [items]);

  if (slices.arcs.length === 0) {
    return (
      <div className="mt-3 flex h-[170px] items-center justify-center rounded-xl border border-dashed border-[#E8DFD1] bg-[#FDFBF7] text-xs text-[#8C7E70]">
        {t(`No ${currency} expenses by category yet`, `暂无 ${currency} 分类消费记录`)}
      </div>
    );
  }

  const safeActiveIdx =
    activeIdx !== null && activeIdx >= 0 && activeIdx < slices.arcs.length ? activeIdx : null;
  const active = safeActiveIdx !== null ? slices.arcs[safeActiveIdx] : null;

  return (
    <div className="mt-3 flex flex-col items-center gap-3 sm:flex-row sm:items-center">
      <div className="relative h-[160px] w-[160px] shrink-0">
        <svg viewBox="0 0 160 160" className="h-full w-full -rotate-90" role="img" aria-label={t("Spending by category", "消费分类环形图")}>
          <circle cx="80" cy="80" r="58" fill="none" stroke="#F4EFE6" strokeWidth="20" />
          {slices.arcs.map((arc, idx) => {
            const isHi = safeActiveIdx === idx;
            return (
              <circle
                key={arc.name}
                cx="80"
                cy="80"
                r="58"
                fill="none"
                stroke={arc.color}
                strokeWidth={isHi ? 24 : 20}
                strokeDasharray={arc.dasharray}
                strokeDashoffset={arc.dashoffset}
                className="transition-all duration-150 cursor-pointer"
                opacity={safeActiveIdx !== null && !isHi ? 0.45 : 1}
                onMouseEnter={() => setActiveIdx(idx)}
                onMouseLeave={() => setActiveIdx(null)}
                onClick={() => setActiveIdx((prev) => (prev === idx ? null : idx))}
              />
            );
          })}
        </svg>
        <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center text-center px-3">
          <span className="text-[10px] font-medium text-[#786D62] truncate max-w-[92px]">
            {active ? active.name : t(`${currency} Total`, `${currency} 合计`)}
          </span>
          <span className="mt-0.5 text-sm font-extrabold tabular-nums text-[#2C2621]">
            {active ? active.value.toLocaleString() : slices.total.toLocaleString()}
          </span>
          <span className="text-[10px] font-semibold text-[#C96A3B]">
            {active ? `${active.pct}%` : currency}
          </span>
        </div>
      </div>

      <div className="w-full flex-1 space-y-1.5 min-w-0">
        {slices.arcs.map((arc, idx) => {
          const isHi = safeActiveIdx === idx;
          return (
            <button
              key={arc.name}
              type="button"
              onMouseEnter={() => setActiveIdx(idx)}
              onMouseLeave={() => setActiveIdx(null)}
              onClick={() => setActiveIdx((prev) => (prev === idx ? null : idx))}
              className={`flex w-full items-center justify-between gap-2 rounded-lg px-2 py-1 text-xs transition cursor-pointer ${
                isHi ? "bg-[#FBF8F3] ring-1 ring-[#E8DFD1]" : "hover:bg-[#FBF8F3]"
              }`}
            >
              <span className="flex items-center gap-2 min-w-0">
                <span
                  className="h-2.5 w-2.5 shrink-0 rounded-full"
                  style={{ backgroundColor: arc.color }}
                />
                <span className="truncate font-medium text-[#2C2621]">{arc.name}</span>
              </span>
              <span className="shrink-0 tabular-nums text-[#6B5F54]">
                <strong className="text-[#2C2621]">{arc.value.toLocaleString()}</strong>{" "}
                <span className="text-[10px] text-[#9A8A78]">({arc.pct}%)</span>
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
