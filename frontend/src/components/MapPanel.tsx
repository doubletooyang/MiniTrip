"use client";

import React, { useEffect, useMemo, useState } from "react";
import { ExternalLink, Map as MapIcon, Navigation, Check, Link2, Trash2 } from "lucide-react";
import { api, isSafeHttpUrl, MapProvider, TripDay, TripDetail } from "@/lib/api";
import { tr, useAppLang } from "@/lib/i18n";

interface Props {
  trip: TripDetail;
  activeDayNumber: number | null;
  isSnapshotMode?: boolean;
  isOffline?: boolean;
  onRefresh: () => Promise<void>;
}

const PROVIDERS: {
  id: MapProvider;
  labelEn: string;
  labelZh: string;
  placeholderEn: string;
  placeholderZh: string;
  searchUrl: (q: string) => string;
  accent: string;
}[] = [
  {
    id: "google",
    labelEn: "Google Maps",
    labelZh: "Google 地图",
    placeholderEn: "Paste a Google My Maps or Google Maps share link (My Maps embeds inline)",
    placeholderZh: "粘贴 Google My Maps 或 Google Maps 分享链接（支持直接页面内嵌）",
    searchUrl: (q) => `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(q)}`,
    accent: "bg-[#2F6F5E] text-white",
  },
  {
    id: "amap",
    labelEn: "Amap",
    labelZh: "高德地图",
    placeholderEn: "Paste an Amap route or collection share link",
    placeholderZh: "粘贴高德地图路线 / 收藏夹分享链接",
    searchUrl: (q) => `https://ditu.amap.com/search?query=${encodeURIComponent(q)}`,
    accent: "bg-[#2B80A8] text-white",
  },
  {
    id: "baidu",
    labelEn: "Baidu Maps",
    labelZh: "百度地图",
    placeholderEn: "Paste a Baidu Maps place or route share link",
    placeholderZh: "粘贴百度地图地点 / 路线分享链接",
    searchUrl: (q) => `https://map.baidu.com/search/${encodeURIComponent(q)}/`,
    accent: "bg-[#3B6FB6] text-white",
  },
];

function detectProviderFromUrl(url: string): MapProvider | null {
  const low = url.toLowerCase();
  if (low.includes("amap.com") || low.includes("gaode")) return "amap";
  if (low.includes("baidu.com")) return "baidu";
  if (low.includes("google.com/maps") || low.includes("maps.app.goo.gl")) return "google";
  return null;
}

function buildEmbedUrl(provider: MapProvider, url: string | null): string | null {
  if (!url || !isSafeHttpUrl(url)) return null;
  const trimmed = url.trim();
  if (provider === "google") {
    try {
      const parsed = new URL(trimmed);
      const host = parsed.hostname.toLowerCase();
      const isGoogleMapsHost =
        host === "www.google.com" ||
        host === "google.com" ||
        host === "maps.google.com" ||
        host.endsWith(".google.com");
      if (!isGoogleMapsHost) return null;
      const mid = parsed.searchParams.get("mid");
      if (mid && /^[A-Za-z0-9_-]+$/.test(mid)) {
        return `https://www.google.com/maps/d/embed?mid=${mid}`;
      }
      if (parsed.pathname.startsWith("/maps/embed")) {
        return trimmed;
      }
    } catch {
      return null;
    }
  }
  return null;
}

export default function MapPanel({
  trip,
  activeDayNumber,
  isSnapshotMode = false,
  isOffline = false,
  onRefresh,
}: Props) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const [scopeDay, setScopeDay] = useState<number | null>(activeDayNumber);

  useEffect(() => {
    setScopeDay(activeDayNumber);
  }, [activeDayNumber]);

  const selectedDayObj: TripDay | null = useMemo(
    () => (scopeDay === null ? null : trip.days.find((d) => d.day_number === scopeDay) || null),
    [scopeDay, trip.days]
  );

  const isInheritingTripMap = Boolean(selectedDayObj && !selectedDayObj.map_url && trip.map_url);
  const effectiveUrl = selectedDayObj?.map_url || trip.map_url || "";
  const effectiveProvider: MapProvider =
    (selectedDayObj?.map_url ? selectedDayObj.map_provider : trip.map_provider) || "google";

  const [providerInput, setProviderInput] = useState<MapProvider>(effectiveProvider);
  const [urlInput, setUrlInput] = useState(
    selectedDayObj ? selectedDayObj.map_url || "" : trip.map_url || ""
  );
  const [savedFlag, setSavedFlag] = useState(false);
  const [mapError, setMapError] = useState<string | null>(null);
  const readOnlyMap = isSnapshotMode || isOffline;

  useEffect(() => {
    if (selectedDayObj) {
      setUrlInput(selectedDayObj.map_url || "");
      setProviderInput(selectedDayObj.map_provider || trip.map_provider || "google");
    } else {
      setUrlInput(trip.map_url || "");
      setProviderInput(trip.map_provider || "google");
    }
  }, [scopeDay, selectedDayObj, trip.map_url, trip.map_provider]);

  const embedUrl = useMemo(
    () => buildEmbedUrl(effectiveProvider, effectiveUrl),
    [effectiveProvider, effectiveUrl]
  );

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (readOnlyMap) return;
    setMapError(null);
    const cleaned = urlInput.trim() || null;
    const autoProv = cleaned ? detectProviderFromUrl(cleaned) || providerInput : providerInput;
    setProviderInput(autoProv);

    try {
      if (selectedDayObj) {
        await api.updateDay(trip.id, selectedDayObj.id, {
          map_provider: autoProv,
          map_url: cleaned,
        });
      } else {
        await api.updateTrip(trip.id, {
          map_provider: autoProv,
          map_url: cleaned,
        });
      }
      await onRefresh();
      setSavedFlag(true);
      setTimeout(() => setSavedFlag(false), 1800);
    } catch (err) {
      setMapError(err instanceof Error ? err.message : t("Failed to save map link. Please retry.", "保存地图链接失败，请稍后重试"));
    }
  };

  const handleClear = async () => {
    if (readOnlyMap) return;
    setMapError(null);
    try {
      setUrlInput("");
      if (selectedDayObj) {
        await api.updateDay(trip.id, selectedDayObj.id, { map_url: null });
      } else {
        await api.updateTrip(trip.id, { map_url: null });
      }
      await onRefresh();
    } catch (err) {
      setMapError(err instanceof Error ? err.message : t("Failed to clear map link. Please retry.", "清除地图链接失败，请稍后重试"));
    }
  };

  const currentProviderMeta = PROVIDERS.find((p) => p.id === effectiveProvider) || PROVIDERS[0];
  const currentProviderLabel = lang === "zh" ? currentProviderMeta.labelZh : currentProviderMeta.labelEn;
  const inputProviderMeta = PROVIDERS.find((p) => p.id === providerInput) || PROVIDERS[0];

  return (
    <div className="space-y-4">
      <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 sm:p-5 shadow-[0_1px_2px_rgba(44,38,33,0.04)] space-y-3.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5">
            <button
              onClick={() => setScopeDay(null)}
              className={`shrink-0 rounded-xl px-3 py-1.5 text-xs font-semibold transition cursor-pointer ${
                scopeDay === null
                  ? "bg-[#C96A3B] text-white"
                  : "border border-[#E8DFD1] bg-[#FBF8F3] text-[#6B5F54] hover:bg-[#F3ECE1]"
              }`}
            >
              {t("Full Trip Map", "总行程地图")}
            </button>
            {trip.days.map((d) => (
              <button
                key={d.id}
                onClick={() => setScopeDay(d.day_number)}
                className={`shrink-0 inline-flex items-center gap-1 rounded-xl px-3 py-1.5 text-xs font-semibold transition cursor-pointer ${
                  scopeDay === d.day_number
                    ? "bg-[#C96A3B] text-white"
                    : "border border-[#E8DFD1] bg-[#FBF8F3] text-[#6B5F54] hover:bg-[#F3ECE1]"
                }`}
              >
                Day {d.day_number}
                {d.map_url && <span className="h-1.5 w-1.5 rounded-full bg-[#2F6F5E]" />}
              </button>
            ))}
          </div>

          <div className="inline-flex rounded-xl bg-[#F3ECE1] p-1">
            {PROVIDERS.map((p) => (
              <button
                key={p.id}
                type="button"
                onClick={() => setProviderInput(p.id)}
                className={`rounded-lg px-2.5 py-1 text-xs font-semibold transition cursor-pointer ${
                  providerInput === p.id ? "bg-white text-[#2C2621] shadow-xs" : "text-[#786D62]"
                }`}
              >
                {lang === "zh" ? p.labelZh : p.labelEn}
              </button>
            ))}
          </div>
        </div>

        {mapError && (
          <div className="rounded-xl border border-[#E7C2B0] bg-[#FDF0E9] px-3 py-2 text-xs text-[#9A4720]">
            ⚠️ {mapError}
          </div>
        )}

        {readOnlyMap ? (
          <p className="text-[11px] text-[#786D62]">
            {t(
              "📱 Read-only offline view: tap below to launch navigation. Ask your Agent to update map links and resend the pocket link.",
              "📱 当前为离线只读视图，可直接点击下方按钮打开导航；如需更改地图链接请在聊天中让 Agent 更新后重发离线链接。"
            )}
          </p>
        ) : (
          <form onSubmit={handleSave} className="flex flex-wrap items-center gap-2">
            <div className="relative flex-1 min-w-[220px]">
              <Link2 className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-[#A89B8D]" />
              <input
                value={urlInput}
                onChange={(e) => {
                  const v = e.target.value;
                  setUrlInput(v);
                  const det = detectProviderFromUrl(v);
                  if (det) setProviderInput(det);
                }}
                placeholder={lang === "zh" ? inputProviderMeta.placeholderZh : inputProviderMeta.placeholderEn}
                className="w-full rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] py-2 pl-9 pr-3 text-xs focus:border-[#C96A3B] focus:bg-white focus:outline-none"
              />
            </div>
            <button
              type="submit"
              className="inline-flex items-center gap-1 rounded-xl bg-[#C96A3B] px-4 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer"
            >
              {savedFlag ? <Check className="h-3.5 w-3.5" /> : null}
              {savedFlag
                ? t("Saved", "已保存")
                : scopeDay === null
                  ? t("Save Trip Map", "保存总地图")
                  : t(`Bind to Day ${scopeDay}`, `绑定到 Day ${scopeDay}`)}
            </button>
            {urlInput && (
              <button
                type="button"
                onClick={handleClear}
                className="rounded-xl border border-[#E8DFD1] p-2 text-[#B0A496] hover:text-[#C96A3B] cursor-pointer"
                title={t("Clear bound link", "清除当前绑定链接")}
              >
                <Trash2 className="h-4 w-4" />
              </button>
            )}
          </form>
        )}

        {isInheritingTripMap && (
          <p className="text-[11px] text-[#786D62]">
            {t(
              `Day ${scopeDay} has no dedicated map yet and is inheriting the Trip Map. You can bind a day-specific link above.`,
              `Day ${scopeDay} 尚未单独绑定地图，当前自动沿用「总行程地图」；你也可以在上方为 Day ${scopeDay} 贴入专属链接。`
            )}
          </p>
        )}
      </div>

      <div className="overflow-hidden rounded-2xl border border-[#E8DFD1] bg-white shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
        {embedUrl ? (
          <div>
            <div className="flex items-center justify-between border-b border-[#F2ECE2] px-4 py-2.5 text-xs">
              <span className="font-semibold text-[#2C2621]">
                {scopeDay === null || isInheritingTripMap ? t("Full Trip", "总行程") : `Day ${scopeDay}`} ·{" "}
                {currentProviderLabel}
              </span>
              {isSafeHttpUrl(effectiveUrl) && (
                <a
                  href={effectiveUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-semibold text-[#2F6F5E] hover:underline"
                >
                  {t(`Open in ${currentProviderLabel}`, `在 ${currentProviderLabel} 中打开`)}
                  <ExternalLink className="h-3.5 w-3.5" />
                </a>
              )}
            </div>
            <iframe
              src={embedUrl}
              className="h-[540px] w-full border-0"
              loading="lazy"
              sandbox="allow-scripts allow-same-origin allow-popups"
              referrerPolicy="no-referrer"
              title="Trip Map"
            />
          </div>
        ) : isSafeHttpUrl(effectiveUrl) ? (
          <div className="flex flex-col items-center justify-center px-6 py-16 text-center">
            <div className="flex h-14 w-14 items-center justify-center rounded-2xl bg-[#FBF8F3] border border-[#E8DFD1]">
              <Navigation className="h-6 w-6 text-[#C96A3B]" />
            </div>
            <h3 className="mt-4 text-base font-bold text-[#2C2621]">
              {t(
                `${currentProviderLabel} Linked (${scopeDay !== null && !isInheritingTripMap ? `Day ${scopeDay}` : "Full Trip"})`,
                `已绑定 ${currentProviderLabel}${scopeDay !== null && !isInheritingTripMap ? `（Day ${scopeDay}）` : "（总行程）"}`
              )}
            </h3>
            <p className="mt-1.5 max-w-md truncate text-xs text-[#786D62]">{effectiveUrl}</p>
            <p className="mt-2 max-w-md text-xs text-[#A89B8D]">
              {t(
                "This map link cannot be embedded inline due to provider headers. Tap below to launch the full map app or browser view.",
                "该地图链接受平台策略限制不支持网页内嵌，点击下方按钮即可一键唤起 App 或浏览器打开完整路线。"
              )}
            </p>
            <a
              href={effectiveUrl}
              target="_blank"
              rel="noopener noreferrer"
              className={`mt-5 inline-flex items-center gap-2 rounded-xl px-5 py-2.5 text-xs font-semibold shadow-xs transition hover:opacity-90 ${currentProviderMeta.accent}`}
            >
              {t(`Open ${currentProviderLabel}`, `打开 ${currentProviderLabel}`)}
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
          </div>
        ) : (
          <div className="flex flex-col items-center justify-center px-6 py-16 text-center">
            <div className="flex h-14 w-14 items-center justify-center rounded-2xl bg-[#FBF8F3] border border-[#E8DFD1]">
              <MapIcon className="h-6 w-6 text-[#B0A496]" />
            </div>
            <h3 className="mt-4 text-base font-bold text-[#2C2621]">
              {t("No Map Bound Yet", "空白地图底座")}
            </h3>
            <p className="mt-1.5 max-w-md text-xs text-[#786D62]">
              {t(
                "Paste a share link above (or ask your Personal Agent to bind one via MCP), or jump straight to search your destination:",
                "在上方选择你习惯的地图并粘贴分享链接（或让 Personal Agent 通过 MCP 绑定），也可直接一键搜索目的地："
              )}
            </p>
            <div className="mt-5 flex flex-wrap justify-center gap-2">
              {PROVIDERS.map((p) => {
                const pLabel = lang === "zh" ? p.labelZh : p.labelEn;
                const dest = trip.destination || trip.title;
                return (
                  <a
                    key={p.id}
                    href={p.searchUrl(dest)}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1.5 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-4 py-2 text-xs font-semibold text-[#2C2621] hover:bg-[#F3ECE1]"
                  >
                    {t(`Search "${dest}" on ${pLabel}`, `去 ${pLabel} 搜索「${dest}」`)}
                    <ExternalLink className="h-3 w-3 text-[#786D62]" />
                  </a>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
