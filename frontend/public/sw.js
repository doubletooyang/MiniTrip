const CACHE_PREFIX = "minitrip-pwa-";
const CACHE_NAME = "minitrip-pwa-v14";
const PRECACHE_ASSETS = [
  "./",
  "./manifest.json",
  "./icon.svg",
  "./apple-touch-icon.png",
  "./icon-192.png",
  "./icon-512.png",
];

function isCriticalAsset(assetUrl) {
  return (
    assetUrl === "./" ||
    assetUrl === "./index.html" ||
    assetUrl.includes("/_next/static/")
  );
}

async function resolvePrecacheList() {
  const merged = new Set(PRECACHE_ASSETS);
  try {
    const res = await fetch("./precache-manifest.json", { cache: "no-store" });
    if (res && res.ok) {
      const data = await res.json();
      if (data && Array.isArray(data.assets)) {
        for (const item of data.assets) {
          if (typeof item === "string" && item.startsWith("./")) {
            merged.add(item);
          }
        }
      }
    }
  } catch {
    // Fallback cleanly to embedded PRECACHE_ASSETS when manifest fetch is unavailable
  }
  return Array.from(merged);
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then(async (cache) => {
        const assets = await resolvePrecacheList();
        const critical = assets.filter(isCriticalAsset);
        const optional = assets.filter((a) => !isCriticalAsset(a));

        // Critical shell & /_next/static/* chunks MUST ALL succeed; if a transient disconnect
        // aborts mid-install, fail install cleanly so any previous complete cache stays intact.
        // Content-hashed `/_next/static/*` assets are immutable so reuse HTTP browser cache
        // (avoids double-downloading JS/CSS over cellular on first mobile visit).
        await Promise.all(
          critical.map(async (assetUrl) => {
            const isHashedImmutable = assetUrl.includes("/_next/static/");
            const req = isHashedImmutable
              ? new Request(assetUrl)
              : new Request(assetUrl, { cache: "reload" });
            const resp = await fetch(req);
            if (!resp || !resp.ok) {
              throw new Error(`Critical precache fetch failed: ${assetUrl} (${resp ? resp.status : "network"})`);
            }
            await cache.put(assetUrl, resp);
          })
        );

        // Icons & manifest are best-effort so an optional missing icon never blocks offline shell
        await Promise.all(
          optional.map(async (assetUrl) => {
            try {
              const req = new Request(assetUrl, { cache: "reload" });
              const resp = await fetch(req);
              if (resp && resp.ok) {
                await cache.put(assetUrl, resp);
              }
            } catch {
              // Ignore optional asset failures
            }
          })
        );
      })
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          // Strictly isolate to MiniTrip caches so sibling apps on `<user>.github.io` are NEVER wiped!
          keys
            .filter((k) => k.startsWith(CACHE_PREFIX) && k !== CACHE_NAME)
            .map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

// Offline-capable fetch strategy:
// - Never intercept `/mcp` or `/api/auth/*`
// - Scope all cache lookups strictly to `CACHE_NAME` so sibling apps on `<user>.github.io` never leak!
self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (!url.protocol.startsWith("http")) return;
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/mcp") || url.pathname.startsWith("/api/auth/")) return;

  const isImmutableChunk = url.pathname.includes("/_next/static/");
  const isMutableStaticAsset =
    url.pathname.endsWith(".png") ||
    url.pathname.endsWith(".svg") ||
    url.pathname.endsWith(".woff2") ||
    url.pathname.endsWith("/manifest.json");

  const isReadApi =
    url.pathname.startsWith("/api/trips") ||
    url.pathname === "/api/bricks" ||
    url.pathname === "/api/providers";

  if (!isImmutableChunk && !isMutableStaticAsset && !isReadApi && req.mode !== "navigate") return;

  if (isImmutableChunk) {
    // True cache-first for content-hashed immutable `/_next/static/*` bundles (zero redundant cellular requests!)
    event.respondWith(
      caches.open(CACHE_NAME).then((cache) =>
        cache.match(req).then((cached) => {
          if (cached) return cached;
          return fetch(req)
            .then((res) => {
              if (res && res.status === 200) {
                cache.put(req, res.clone()).catch(() => {});
              }
              return res;
            })
            .catch(() => new Response("", { status: 503 }));
        })
      )
    );
    return;
  }

  if (isMutableStaticAsset) {
    event.respondWith(
      caches.open(CACHE_NAME).then((cache) =>
        cache.match(req).then((cached) => {
          const net = fetch(req)
            .then((res) => {
              if (res && res.status === 200) {
                cache.put(req, res.clone()).catch(() => {});
              }
              return res;
            })
            .catch(() => cached || new Response("", { status: 503 }));
          return cached || net;
        })
      )
    );
    return;
  }

  // Network-first with strictly CACHE_NAME-scoped offline fallback
  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.status === 200) {
          const clone = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
        }
        return res;
      })
      .catch(() =>
        caches.open(CACHE_NAME).then((cache) =>
          cache.match(req, { ignoreSearch: req.mode === "navigate" }).then((cached) => {
            if (cached) return cached;
            if (req.mode === "navigate") {
              return cache.match("./").then((r) => r || cache.match("./index.html"));
            }
            return new Response(JSON.stringify({ detail: "offline" }), {
              status: 503,
              headers: { "Content-Type": "application/json" },
            });
          })
        )
      )
  );
});
