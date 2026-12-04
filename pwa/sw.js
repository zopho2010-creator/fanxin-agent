const CACHE_NAME = "fanxin-v1-frontend-20261204-1";

const STATIC_ASSETS = [
  "/manifest.webmanifest",
  "/icon-192.png",
  "/icon-512.png",
  "/logo.png"
];
const CACHEABLE_SHELL_PATHS = new Set(["/bots", ...STATIC_ASSETS]);

self.addEventListener("install", event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(cache => cache.addAll(STATIC_ASSETS))
  );
  self.skipWaiting();
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(
        keys
          .filter(key => (key === "fanxin-v1-static" || key.startsWith("fanxin-v1-frontend-")) && key !== CACHE_NAME)
          .map(key => caches.delete(key))
      )
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", event => {
  if (event.request.method !== "GET") return;

  const url = new URL(event.request.url);

  if (url.origin !== self.location.origin) return;
  // Shared design system and navigation carry a content hash: answer from the cache, fetch once per version.
  if (url.pathname.startsWith("/ui/") && url.searchParams.has("v")) {
    event.respondWith(caches.open(CACHE_NAME).then(cache => cache.match(event.request).then(cached => cached || fetch(event.request).then(response => {
      if (response.ok) {
        const copy = response.clone();
        event.waitUntil(cache.keys().then(keys => Promise.all(keys
          .filter(key => { const old = new URL(key.url); return old.pathname === url.pathname && old.search !== url.search; })
          .map(key => cache.delete(key)))).then(() => cache.put(event.request, copy)));
      }
      return response;
    }))));
    return;
  }
  if (!CACHEABLE_SHELL_PATHS.has(url.pathname)) return;

  event.respondWith(
    fetch(event.request).then(response => {
      if (response.ok) {
        const copy = response.clone();
        event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.put(event.request, copy)));
      }
      return response;
    }).catch(() => caches.match(event.request).then(cached =>
      cached || new Response("离线时应用外壳不可用，请重新连接网络。", {status: 503, headers: {"Content-Type": "text/plain; charset=utf-8"}})
    ))
  );
});
