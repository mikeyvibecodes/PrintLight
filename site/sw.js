// Offline support. Vendor files are versioned and never change: cache first.
// Everything else: network first, cached copy when offline.
const CACHE = "print-friendly-v5";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) if (key !== CACHE) await caches.delete(key);
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.includes("/vendor/")) {
    event.respondWith((async () => {
      const cache = await caches.open(CACHE);
      const hit = await cache.match(event.request, { ignoreSearch: true });
      if (hit) return hit;
      const response = await fetch(event.request);
      if (response.ok) cache.put(event.request, response.clone());
      return response;
    })());
    return;
  }
  event.respondWith((async () => {
    const cache = await caches.open(CACHE);
    try {
      // no-cache: always ask the server (a cheap 304 when nothing changed),
      // so a new deploy shows up at once instead of after the 10 min HTTP cache.
      const response = await fetch(url.href, { cache: "no-cache", credentials: "same-origin" });
      if (response.ok) cache.put(event.request, response.clone());
      return response;
    } catch (err) {
      const hit = await cache.match(event.request, { ignoreSearch: true });
      if (hit) return hit;
      throw err;
    }
  })());
});
