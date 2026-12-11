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

type EmbedEngine = "google" | "amap" | "osm";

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
    placeholderEn: "Paste a Google Maps route, place, or My Maps share link",
    placeholderZh: "粘贴 Google 地图路线、地点或 My Maps 分享链接",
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
  if (low.includes("google.com/maps") || low.includes("maps.google.") || low.includes("maps.app.goo.gl")) {
    return "google";
  }
  return null;
}

function decodeSegment(seg: string): string {
  try {
    return decodeURIComponent(seg.replace(/\+/g, " ")).trim();
  } catch {
    return seg.replace(/\+/g, " ").trim();
  }
}

function parseMapMeta(url: string | null) {
  const result: {
    stops: string[];
    query: string | null;
    coords: { lat: number; lng: number } | null;
    myMapsMid: string | null;
  } = { stops: [], query: null, coords: null, myMapsMid: null };

  if (!url || !isSafeHttpUrl(url)) return result;
  const trimmed = url.trim();
  try {
    const parsed = new URL(trimmed);
    const host = parsed.hostname.toLowerCase();

    const atMatch = trimmed.match(/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)/);
    if (atMatch) {
      const lat = Number(atMatch[1]);
      const lng = Number(atMatch[2]);
      if (Number.isFinite(lat) && Number.isFinite(lng) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180) {
        result.coords = { lat, lng };
      }
    }

    const posParam = parsed.searchParams.get("position") || parsed.searchParams.get("location");
    if (!result.coords && posParam) {
      const parts = posParam.split(",").map(Number);
      if (parts.length >= 2 && parts.every((n) => Number.isFinite(n)) && Math.abs(parts[1]) <= 90) {
        result.coords = { lat: parts[1], lng: parts[0] };
      }
    }

    if (host.includes("google.")) {
      const mid = parsed.searchParams.get("mid");
      if (mid && /^[A-Za-z0-9_-]+$/.test(mid)) result.myMapsMid = mid;

      const dirIdx = parsed.pathname.indexOf("/maps/dir/");
      if (dirIdx !== -1) {
        const segs = parsed.pathname.slice(dirIdx + "/maps/dir/".length).split("/").filter(Boolean);
        for (const seg of segs) {
          if (seg.startsWith("@") || seg.startsWith("data=") || seg.startsWith("am=")) break;
          const clean = decodeSegment(seg);
          if (clean && clean !== "''") result.stops.push(clean);
        }
      }

      const placeIdx = parsed.pathname.indexOf("/maps/place/");
      if (placeIdx !== -1) {
        const seg = parsed.pathname.slice(placeIdx + "/maps/place/".length).split("/")[0] || "";
        const clean = decodeSegment(seg);
        if (clean && !clean.startsWith("@")) {
          result.query = clean;
          if (result.stops.length === 0) result.stops.push(clean);
        }
      }

      const q = parsed.searchParams.get("q") || parsed.searchParams.get("query");
      if (q && q.trim()) {
        result.query = q.trim();
        if (result.stops.length === 0) result.stops.push(q.trim());
      }
    }

    const kw =
      parsed.searchParams.get("keyword") ||
      parsed.searchParams.get("query") ||
      parsed.searchParams.get("name") ||
      parsed.searchParams.get("q");
    if (!result.query && kw && kw.trim()) {
      result.query = kw.trim();
    }
  } catch {
    return result;
  }
  return result;
}

function buildEmbedUrl(
  engine: EmbedEngine,
  url: string | null,
  fallbackQuery: string,
  selectedStop: string | null,
  lang: "en" | "zh"
): string | null {
  const hl = lang === "zh" ? "zh-CN" : "en";
  const meta = parseMapMeta(url);
  const cleanFallback = fallbackQuery.trim();

  if (selectedStop && selectedStop.trim()) {
    if (engine === "amap") {
      return `https://uri.amap.com/search?keyword=${encodeURIComponent(selectedStop.trim())}&callnative=0`;
    }
    if (engine === "google") {
      return `https://maps.google.com/maps?q=${encodeURIComponent(selectedStop.trim())}&hl=${hl}&output=embed`;
    }
    return null;
  }

  if (engine === "google") {
    if (meta.myMapsMid) return `https://www.google.com/maps/d/embed?mid=${meta.myMapsMid}`;
    if (url && isSafeHttpUrl(url)) {
      try {
        const parsed = new URL(url.trim());
        const host = parsed.hostname.toLowerCase();
        if (
          (host === "www.google.com" || host === "maps.google.com" || host === "google.com") &&
          (parsed.pathname.startsWith("/maps/embed") || parsed.searchParams.get("output") === "embed")
        ) {
          return url.trim();
        }
      } catch {
        // ignore
      }
    }
    if (meta.stops.length >= 2) {
      const saddr = encodeURIComponent(meta.stops[0]);
      const daddr = meta.stops.slice(1).map((s) => encodeURIComponent(s)).join("+to:");
      return `https://maps.google.com/maps?saddr=${saddr}&daddr=${daddr}&hl=${hl}&output=embed`;
    }
    if (meta.query) {
      return `https://maps.google.com/maps?q=${encodeURIComponent(meta.query)}&hl=${hl}&output=embed`;
    }
    if (meta.coords) {
      return `https://maps.google.com/maps?q=${meta.coords.lat},${meta.coords.lng}&z=13&hl=${hl}&output=embed`;
    }
    if (cleanFallback) {
      return `https://maps.google.com/maps?q=${encodeURIComponent(cleanFallback)}&hl=${hl}&output=embed`;
    }
    return null;
  }

  if (engine === "amap") {
    if (url && isSafeHttpUrl(url)) {
      try {
        const parsed = new URL(url.trim());
        if (parsed.hostname.toLowerCase() === "uri.amap.com") {
          parsed.searchParams.set("callnative", "0");
          return parsed.toString();
        }
      } catch {
        // ignore
      }
    }
    if (meta.coords) {
      const label = meta.query || meta.stops[0] || cleanFallback || "Location";
      return `https://uri.amap.com/marker?position=${meta.coords.lng},${meta.coords.lat}&name=${encodeURIComponent(label)}&callnative=0`;
    }
    const kw = meta.query || meta.stops[0] || cleanFallback;
    if (kw) {
      return `https://uri.amap.com/search?keyword=${encodeURIComponent(kw)}&callnative=0`;
    }
    return null;
  }

  if (engine === "osm" && meta.coords) {
    const { lat, lng } = meta.coords;
    const bbox = `${(lng - 0.06).toFixed(5)},${(lat - 0.04).toFixed(5)},${(lng + 0.06).toFixed(5)},${(lat + 0.04).toFixed(5)}`;
    return `https://www.openstreetmap.org/export/embed.html?bbox=${bbox}&layer=mapnik&marker=${lat.toFixed(5)},${lng.toFixed(5)}`;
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
  const [selectedStop, setSelectedStop] = useState<string | null>(null);

  useEffect(() => {
    setScopeDay(activeDayNumber);
    setSelectedStop(null);
  }, [activeDayNumber]);

  const selectedDayObj: TripDay | null = useMemo(
    () => (scopeDay === null ? null : trip.days.find((d) => d.day_number === scopeDay) || null),
    [scopeDay, trip.days]
  );

  const isInheritingTripMap = Boolean(selectedDayObj && !selectedDayObj.map_url && trip.map_url);
  const effectiveUrl = selectedDayObj?.map_url || trip.map_url || "";
  const effectiveProvider: MapProvider =
    (selectedDayObj?.map_url ? selectedDayObj.map_provider : trip.map_provider) || "google";

  const [embedEngine, setEmbedEngine] = useState<EmbedEngine>(
    effectiveProvider === "amap" ? "amap" : "google"
  );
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
    setSelectedStop(null);
  }, [scopeDay, selectedDayObj, trip.map_url, trip.map_provider]);

  const mapMeta = useMemo(() => parseMapMeta(effectiveUrl), [effectiveUrl]);
  const fallbackQuery = useMemo(() => {
    if (selectedDayObj) {
      const cleanTitle = selectedDayObj.title.replace(/^Day\s*\d+\s*[｜|·:\-—]?\s*/i, "").trim();
      return `${trip.destination || trip.title} ${cleanTitle}`.trim();
    }
    return (trip.destination || trip.title || "").trim();
  }, [selectedDayObj, trip.destination, trip.title]);

  const embedUrl = useMemo(
    () => buildEmbedUrl(embedEngine, effectiveUrl, fallbackQuery, selectedStop, lang),
    [embedEngine, effectiveUrl, fallbackQuery, selectedStop, lang]
  );

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (readOnlyMap) return;
    setMapError(null);
    const cleaned = urlInput.trim() || null;
    const autoProv = cleaned ? detectProviderFromUrl(cleaned) || providerInput : providerInput;
    setProviderInput(autoProv);
    if (autoProv === "amap") setEmbedEngine("amap");
    else if (autoProv === "google") setEmbedEngine("google");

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
  const currentProviderLabel =
    embedEngine === "amap"
      ? t("Amap", "高德地图")
      : embedEngine === "osm"
      ? "OpenStreetMap"
      : t("Google Maps", "Google 地图");
  const inputProviderMeta = PROVIDERS.find((p) => p.id === providerInput) || PROVIDERS[0];
  const externalHref = isSafeHttpUrl(effectiveUrl)
    ? effectiveUrl
    : currentProviderMeta.searchUrl(selectedStop || fallbackQuery);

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
            {(["google", "amap"] as EmbedEngine[]).map((eng) => (
              <button
                key={eng}
                type="button"
                onClick={() => setEmbedEngine(eng)}
                className={`rounded-lg px-2.5 py-1 text-xs font-semibold transition cursor-pointer ${
                  embedEngine === eng ? "bg-white text-[#2C2621] shadow-xs" : "text-[#786D62]"
                }`}
              >
                {eng === "google" ? t("Google Maps", "Google 地图") : t("Amap", "高德地图")}
              </button>
            ))}
            {mapMeta.coords && (
              <button
                type="button"
                onClick={() => setEmbedEngine("osm")}
                className={`rounded-lg px-2.5 py-1 text-xs font-semibold transition cursor-pointer ${
                  embedEngine === "osm" ? "bg-white text-[#2C2621] shadow-xs" : "text-[#786D62]"
                }`}
              >
                OSM
              </button>
            )}
          </div>
        </div>

        {mapMeta.stops.length > 1 && (
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar sm:flex-wrap">
            <button
              type="button"
              onClick={() => setSelectedStop(null)}
              className={`shrink-0 rounded-full border px-2.5 py-1 text-[11px] font-semibold transition cursor-pointer ${
                selectedStop === null
                  ? "border-[#2F6F5E] bg-[#ECF6F2] text-[#2F6F5E]"
                  : "border-[#E8DFD1] bg-[#FBF8F3] text-[#6B5F54]"
              }`}
            >
              {t("Full Route", "全程路线")}
            </button>
            {mapMeta.stops.map((st, idx) => (
              <button
                key={`${st}-${idx}`}
                type="button"
                onClick={() => setSelectedStop(st)}
                className={`shrink-0 rounded-full border px-2.5 py-1 text-[11px] font-medium transition cursor-pointer ${
                  selectedStop === st
                    ? "border-[#2F6F5E] bg-[#ECF6F2] text-[#2F6F5E] font-semibold"
                    : "border-[#E8DFD1] bg-[#FBF8F3] text-[#2C2621]"
                }`}
              >
                {idx + 1}. {st}
              </button>
            ))}
          </div>
        )}

        {mapError && (
          <div className="rounded-xl border border-[#E7C2B0] bg-[#FDF0E9] px-3 py-2 text-xs text-[#9A4720]">
            {mapError}
          </div>
        )}

        {readOnlyMap ? (
          <p className="text-[11px] text-[#786D62]">
            {t(
              "Offline view: browse maps inline when connected, or open external navigation.",
              "离线查看模式：联网时可直接在此浏览地图，或点右上角打开外部导航。"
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
              `Day ${scopeDay} inherits the Trip Map. You can bind a day-specific link above.`,
              `Day ${scopeDay} 当前沿用总行程地图，也可在上方绑定当天专属链接。`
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
                {selectedStop ? ` · ${selectedStop}` : ""}
              </span>
              {isSafeHttpUrl(externalHref) && (
                <a
                  href={externalHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-semibold text-[#2F6F5E] hover:underline"
                >
                  {t("Open External", "外部打开")}
                  <ExternalLink className="h-3.5 w-3.5" />
                </a>
              )}
            </div>
            <iframe
              src={embedUrl}
              className="h-[52vh] min-h-[340px] max-h-[520px] sm:h-[520px] w-full border-0"
              loading="lazy"
              sandbox="allow-scripts allow-same-origin allow-popups allow-forms"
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
              {t("Map Linked", "已绑定地图链接")}
            </h3>
            <p className="mt-1.5 max-w-md truncate text-xs text-[#786D62]">{effectiveUrl}</p>
            <a
              href={effectiveUrl}
              target="_blank"
              rel="noopener noreferrer"
              className={`mt-5 inline-flex items-center gap-2 rounded-xl px-5 py-2.5 text-xs font-semibold shadow-xs transition hover:opacity-90 ${currentProviderMeta.accent}`}
            >
              {t("Open Map", "打开地图")}
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
          </div>
        ) : (
          <div className="flex flex-col items-center justify-center px-6 py-16 text-center">
            <div className="flex h-14 w-14 items-center justify-center rounded-2xl bg-[#FBF8F3] border border-[#E8DFD1]">
              <MapIcon className="h-6 w-6 text-[#B0A496]" />
            </div>
            <h3 className="mt-4 text-base font-bold text-[#2C2621]">
              {t("No Map Bound Yet", "暂未绑定地图")}
            </h3>
            <p className="mt-1.5 max-w-md text-xs text-[#786D62]">
              {t(
                "Paste a map link above, or search your destination directly:",
                "在上方粘贴地图分享链接，或直接搜索目的地："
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
