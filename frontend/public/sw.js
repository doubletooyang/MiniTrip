const CACHE_NAME = "minitrip-pwa-v11";
const SHELL_ASSETS = [
  "/",
  "/manifest.json",
  "/icon.svg",
  "/apple-touch-icon.png",
  "/icon-192.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
      )
      .then(() => self.clients.claim())
  );
});

// Offline-capable fetch strategy:
// - Never intercept `/mcp` or `/api/auth/*`
// - Cache static `/_next/static/*` assets + read-only trip APIs so travelers can still read
//   itineraries offline on flights or subways when mobile data drops!
self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (!url.protocol.startsWith("http")) return;
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/mcp") || url.pathname.startsWith("/api/auth/")) return;

  const isStaticAsset =
    url.pathname.startsWith("/_next/static/") ||
    url.pathname.endsWith(".png") ||
    url.pathname.endsWith(".svg") ||
    url.pathname === "/manifest.json";

  const isReadApi =
    url.pathname.startsWith("/api/trips") ||
    url.pathname === "/api/bricks" ||
    url.pathname === "/api/providers";

  if (!isStaticAsset && !isReadApi && req.mode !== "navigate") return;

  if (isStaticAsset) {
    event.respondWith(
      caches.match(req).then((cached) => {
        const net = fetch(req)
          .then((res) => {
            if (res && res.status === 200) {
              const clone = res.clone();
              caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
            }
            return res;
          })
          .catch(() => cached);
        return cached || net;
      })
    );
    return;
  }

  // Network-first with cached offline fallback for navigations & read-only itinerary/ledger APIs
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
        caches.match(req).then((cached) => {
          if (cached) return cached;
          if (req.mode === "navigate") return caches.match("/");
          return new Response(JSON.stringify({ detail: "offline" }), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          });
        })
      )
  );
});
