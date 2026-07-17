{% load static %}
/*
 * Shift OS service worker. RENDERED, not static -- see sw_js view.
 *
 * Two reasons this is a template:
 *
 * 1. Scope. A worker served from /static/shifts/sw.js can only control
 *    /static/shifts/, so its navigation handler never ran for real pages.
 *    Served from /sw.js it controls the whole origin.
 * 2. Hashing. ManifestStaticFilesStorage serves app.<hash>.css in production,
 *    but this file used to hardcode the unhashed path -- so the precache was
 *    written under keys the page never requested and was never once read.
 *
 * Caching policy is deliberately narrow: STATIC ASSETS ONLY. An earlier version
 * pre-cached "/" and cached every GET, which stored the authenticated dashboard
 * on a shared floor tablet and served it to the next person to open the app.
 * Never cache a navigation or any credentialed response here.
 */
const CACHE = "{{ cache_version }}";

const ASSETS = [
  "{% static 'shifts/app.css' %}",
  "{% static 'shifts/app.js' %}",
  "{% static 'shifts/htmx.min.js' %}",
  "{% static 'shifts/offline.html' %}",
];

const OFFLINE_URL = "{% static 'shifts/offline.html' %}";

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
    event.respondWith(fetch(request).catch(() => caches.match(OFFLINE_URL)));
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
