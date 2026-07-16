/*
 * Shift OS service worker.
 *
 * Caching policy is deliberately narrow: STATIC ASSETS ONLY.
 *
 * The previous version pre-cached "/" and ran a network-first-with-cache-put on
 * every GET, which stored the authenticated dashboard in the Cache Storage of a
 * shared floor tablet. The next person to open the app offline -- or after
 * logging out -- was served the previous user's shift, tasks and manager notes.
 * Never cache a navigation or any credentialed response here.
 */
const CACHE = "shift-os-static-v2";

const ASSETS = [
  "/static/shifts/app.css",
  "/static/shifts/app.js",
  "/static/shifts/htmx.min.js",
  "/static/shifts/offline.html",
];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(ASSETS)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  // Drop every previous cache, including v1, which may still hold a cached
  // authenticated dashboard from before this policy existed.
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function isCacheableAsset(request) {
  const url = new URL(request.url);
  return (
    url.origin === self.location.origin &&
    url.pathname.startsWith("/static/") &&
    request.method === "GET"
  );
}

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;

  // Navigations always go to the network. Offline gets a static shell, never a
  // stale copy of somebody's dashboard.
  if (request.mode === "navigate") {
    event.respondWith(fetch(request).catch(() => caches.match("/static/shifts/offline.html")));
    return;
  }

  if (!isCacheableAsset(request)) return;

  event.respondWith(
    caches.match(request).then((hit) => {
      if (hit) return hit;
      return fetch(request).then((response) => {
        // Only store clean, same-origin, uncredentialed static responses.
        if (response.ok && response.type === "basic") {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(request, copy));
        }
        return response;
      });
    })
  );
});

// Purge everything on logout so a shared device retains nothing.
self.addEventListener("message", (event) => {
  if (event.data === "purge") {
    caches.keys().then((keys) => keys.forEach((k) => caches.delete(k)));
  }
});
