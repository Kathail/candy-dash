/* Candy Dash lightweight network-first service worker.
 *
 * - Strictly network-first: never serves stale pages while online.
 * - Caches only static assets (/static/) and route views (/route) for dead-zone resilience.
 * - Clears route caches immediately on logout or auth redirect.
 */
const CACHE_NAME = "candy-dash-v1";

self.addEventListener("install", (event) => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);

  if (url.origin !== self.location.origin) return;

  // Clear cached pages whenever user logs out
  if (req.method === "POST" && url.pathname === "/logout") {
    event.waitUntil(caches.delete(CACHE_NAME));
    return;
  }

  // Only cache safe GET requests for static assets and route pages
  if (req.method !== "GET") return;
  const isStatic = url.pathname.startsWith("/static/");
  const isRoutePage = url.pathname === "/route" || url.pathname === "/route/" || url.pathname === "/route/summary";
  if (!isStatic && !isRoutePage) return;

  event.respondWith(
    fetch(req)
      .then((res) => {
        // If session expired and redirected to login, drop cached pages
        if (res.redirected && res.url && new URL(res.url).pathname.startsWith("/login")) {
          caches.delete(CACHE_NAME);
          return res;
        }
        if (res.ok && res.type === "basic") {
          const copy = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req))
  );
});
