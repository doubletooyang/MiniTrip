export type MapProvider = "google" | "amap" | "baidu";
export type MapEmbedEngine = "google" | "amap" | "osm";

export interface ParsedMapInfo {
  provider: MapProvider;
  stops: string[];
  query: string | null;
  coords: { lat: number; lng: number } | null;
  isMyMaps: boolean;
  myMapsMid: string | null;
}

export function isSafeHttpUrl(raw: unknown): boolean {
  if (typeof raw !== "string" || !raw.trim()) return false;
  try {
    const parsed = new URL(raw.trim());
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function detectMapProvider(url: string): MapProvider | null {
  const low = (url || "").toLowerCase();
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

export function parseMapUrl(url: string | null | undefined, fallbackProvider: MapProvider = "google"): ParsedMapInfo {
  const base: ParsedMapInfo = {
    provider: fallbackProvider,
    stops: [],
    query: null,
    coords: null,
    isMyMaps: false,
    myMapsMid: null,
  };
  if (!url || !isSafeHttpUrl(url)) return base;

  const trimmed = url.trim();
  const detected = detectMapProvider(trimmed);
  if (detected) base.provider = detected;

  try {
    const parsed = new URL(trimmed);
    const host = parsed.hostname.toLowerCase();
    const path = parsed.pathname;

    // Extract coordinates from @lat,lng or query params
    const atMatch = trimmed.match(/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)/);
    if (atMatch) {
      const lat = Number(atMatch[1]);
      const lng = Number(atMatch[2]);
      if (Number.isFinite(lat) && Number.isFinite(lng) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180) {
        base.coords = { lat, lng };
      }
    }

    const posParam = parsed.searchParams.get("position") || parsed.searchParams.get("location");
    if (!base.coords && posParam) {
      const parts = posParam.split(",").map(Number);
      if (parts.length >= 2 && parts.every((n) => Number.isFinite(n))) {
        // Amap uses lng,lat
        const [a, b] = parts;
        if (Math.abs(b) <= 90 && Math.abs(a) <= 180) {
          base.coords = { lat: b, lng: a };
        }
      }
    }

    const mlat = Number(parsed.searchParams.get("mlat"));
    const mlon = Number(parsed.searchParams.get("mlon"));
    if (!base.coords && Number.isFinite(mlat) && Number.isFinite(mlon) && parsed.searchParams.has("mlat")) {
      base.coords = { lat: mlat, lng: mlon };
    }

    // Google My Maps
    if (host.includes("google.")) {
      const mid = parsed.searchParams.get("mid");
      if (mid && /^[A-Za-z0-9_-]+$/.test(mid)) {
        base.isMyMaps = true;
        base.myMapsMid = mid;
      }

      // /maps/dir/Stop1/Stop2/Stop3/...
      const dirIdx = path.indexOf("/maps/dir/");
      if (dirIdx !== -1) {
        const tail = path.slice(dirIdx + "/maps/dir/".length);
        const rawSegs = tail.split("/").filter(Boolean);
        const stops: string[] = [];
        for (const seg of rawSegs) {
          if (seg.startsWith("@") || seg.startsWith("data=") || seg.startsWith("am=")) break;
          const clean = decodeSegment(seg);
          if (clean && clean !== "''") stops.push(clean);
        }
        base.stops = stops;
      }

      // /maps/place/<PlaceName>
      const placeIdx = path.indexOf("/maps/place/");
      if (placeIdx !== -1) {
        const tail = path.slice(placeIdx + "/maps/place/".length);
        const seg = tail.split("/")[0] || "";
        const clean = decodeSegment(seg);
        if (clean && !clean.startsWith("@")) {
          base.query = clean;
          if (base.stops.length === 0) base.stops = [clean];
        }
      }

      // ?q=... or ?query=...
      const q = parsed.searchParams.get("q") || parsed.searchParams.get("query");
      if (q && q.trim()) {
        base.query = q.trim();
        if (base.stops.length === 0) base.stops = [q.trim()];
      }
    }

    // Amap / Baidu keyword extraction
    const kw =
      parsed.searchParams.get("keyword") ||
      parsed.searchParams.get("query") ||
      parsed.searchParams.get("name") ||
      parsed.searchParams.get("q");
    if (!base.query && kw && kw.trim()) {
      base.query = kw.trim();
    }
  } catch {
    return base;
  }

  return base;
}

export function buildInAppMapEmbedUrl(opts: {
  engine: MapEmbedEngine;
  url: string | null | undefined;
  fallbackQuery: string;
  selectedStop?: string | null;
  lang: "zh" | "en";
}): string | null {
  const { engine, url, fallbackQuery, selectedStop, lang } = opts;
  const hl = lang === "zh" ? "zh-CN" : "en";
  const info = parseMapUrl(url);
  const cleanFallback = (fallbackQuery || "").trim();

  // If user clicked a specific route stop chip, focus directly on that stop
  if (selectedStop && selectedStop.trim()) {
    const stop = selectedStop.trim();
    if (engine === "amap") {
      return `https://uri.amap.com/search?keyword=${encodeURIComponent(stop)}&callnative=0`;
    }
    if (engine === "google") {
      return `https://maps.google.com/maps?q=${encodeURIComponent(stop)}&hl=${hl}&output=embed`;
    }
    return null;
  }

  if (engine === "google") {
    if (info.isMyMaps && info.myMapsMid) {
      return `https://www.google.com/maps/d/embed?mid=${info.myMapsMid}`;
    }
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
    if (info.stops.length >= 2) {
      const saddr = encodeURIComponent(info.stops[0]);
      const daddr = info.stops.slice(1).map((s) => encodeURIComponent(s)).join("+to:");
      return `https://maps.google.com/maps?saddr=${saddr}&daddr=${daddr}&hl=${hl}&output=embed`;
    }
    if (info.query) {
      return `https://maps.google.com/maps?q=${encodeURIComponent(info.query)}&hl=${hl}&output=embed`;
    }
    if (info.coords) {
      return `https://maps.google.com/maps?q=${info.coords.lat},${info.coords.lng}&z=13&hl=${hl}&output=embed`;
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
    if (info.coords) {
      const label = info.query || info.stops[0] || cleanFallback || "Location";
      return `https://uri.amap.com/marker?position=${info.coords.lng},${info.coords.lat}&name=${encodeURIComponent(label)}&callnative=0`;
    }
    const kw = info.query || info.stops[0] || cleanFallback;
    if (kw) {
      return `https://uri.amap.com/search?keyword=${encodeURIComponent(kw)}&callnative=0`;
    }
    return null;
  }

  if (engine === "osm") {
    if (info.coords) {
      const { lat, lng } = info.coords;
      const dLng = 0.06;
      const dLat = 0.04;
      const bbox = `${(lng - dLng).toFixed(5)},${(lat - dLat).toFixed(5)},${(lng + dLng).toFixed(5)},${(lat + dLat).toFixed(5)}`;
      return `https://www.openstreetmap.org/export/embed.html?bbox=${bbox}&layer=mapnik&marker=${lat.toFixed(5)},${lng.toFixed(5)}`;
    }
    return null;
  }

  return null;
}

export function buildProviderSearchUrl(provider: MapProvider, query: string): string {
  const q = encodeURIComponent((query || "").trim());
  if (provider === "amap") return `https://ditu.amap.com/search?query=${q}`;
  if (provider === "baidu") return `https://map.baidu.com/search/${q}/`;
  return `https://www.google.com/maps/search/?api=1&query=${q}`;
}
