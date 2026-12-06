const STATIC_CACHE = "stick-static-v2";
const OFFLINE_URL = "/static/offline.html";
const PRECACHE_ASSETS = [
  "/manifest.webmanifest",
  "/static/config.js",
  "/static/offline.html",
  "/static/pwa-install.css",
  "/static/pwa-install.js",
  "/static/stick-logo.svg",
  "/static/welcome-cover.svg",
  "/static/icons/stick-logo.svg",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/icon-maskable-512.png",
  "/static/icons/apple-touch-icon.png",
  "/apple-touch-icon.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(STATIC_CACHE)
      .then((cache) => Promise.allSettled(PRECACHE_ASSETS.map((url) => cache.add(url))))
      .catch(() => undefined)
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== STATIC_CACHE).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

function networkFirstWithCache(request) {
  return fetch(request)
    .then((resp) => {
      if (resp && resp.ok) {
        const copy = resp.clone();
        caches.open(STATIC_CACHE).then((cache) => cache.put(request, copy)).catch(() => undefined);
      }
      return resp;
    })
    .catch(() => caches.match(request));
}

function staleWhileRevalidate(request) {
  return caches.match(request).then((cached) => {
    const networkFetch = fetch(request)
      .then((resp) => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(STATIC_CACHE).then((cache) => cache.put(request, copy)).catch(() => undefined);
        }
        return resp;
      })
      .catch(() => undefined);
    return cached || networkFetch;
  });
}

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/auth/") || url.pathname.startsWith("/api/") || url.pathname.startsWith("/projects") || url.pathname.startsWith("/speech") || url.pathname.startsWith("/presentation") || url.pathname.startsWith("/slides")) {
    return;
  }

  if (event.request.mode === "navigate") {
    event.respondWith(
      fetch(event.request).catch(async () => {
        const cachedOffline = await caches.match(OFFLINE_URL);
        return cachedOffline || Response.error();
      })
    );
    return;
  }

  if (url.pathname === "/manifest.webmanifest" || url.pathname === "/static/config.js") {
    event.respondWith(networkFirstWithCache(event.request));
    return;
  }

  const isStaticAsset =
    url.pathname.startsWith("/static/") ||
    url.pathname === "/apple-touch-icon.png" ||
    url.pathname === "/apple-touch-icon-precomposed.png";
  if (!isStaticAsset) return;

  event.respondWith(staleWhileRevalidate(event.request));
});
