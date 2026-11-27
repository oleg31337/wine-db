/* wine-db service worker.
 *
 * Scope: "/" (this file is served from the app root, so it controls the whole
 * origin). Served by app/main.py at GET /sw.js with `Cache-Control: no-cache`
 * so the browser always revalidates the worker script itself - an
 * indefinitely-cached worker can never be updated.
 *
 * CACHING POLICY (deliberately conservative - this app is authenticated and
 * private, so the default is "do not interfere"):
 *
 *   navigations (HTML)  network-first. On failure -> /offline.html.
 *                       HTML is NEVER cached: it always comes from the server,
 *                       so a deploy can't be masked by an old document, and a
 *                       logged-out session can't be resurrected from cache.
 *   /api/*              NOT INTERCEPTED AT ALL. Authenticated JSON must never be
 *                       cached or replayed, and the worker must not sit between
 *                       the app and its CSRF-protected endpoints. (The server
 *                       already sends `Cache-Control: no-store` for these.)
 *   /assets/*           network-first. Freshness wins over speed: every load
 *                       revalidates the asset (conditional GET, 304 = cheap), so
 *                       a change on the server shows up on the very next load
 *                       instead of waiting for the ?v= stamp to change. The copy
 *                       in the cache is only used when the network fails.
 *                       (Cache-first was tried here and removed: it silently
 *                       served old JS/CSS whenever a deploy reused a version
 *                       stamp, which is exactly the "my change isn't showing up"
 *                       trap.)
 *   everything else     untouched (e.g. /healthz, /manifest.webmanifest: the
 *   + cross-origin      worker added no value there; browsers handle them).
 *
 * Adding Web Push later does not conflict with any of the above: it needs
 * `push`/`pushsubscriptionchange` listeners and a `push`+`data` CSP addition in
 * app/main.py, but no change to these strategies. See the README.
 *
 * VERSION: bump when you change this file's caching behaviour OR the contents
 * of /offline.html (the precached copy is only refreshed when a new worker
 * installs). Asset entries do not need a bump - the cache is bounded by
 * MAX_STATIC_ENTRIES and assets are revalidated on every load anyway.
 */

"use strict";

var VERSION = "v2";
var CACHE_PREFIX = "wine-db-static-";
var STATIC_CACHE = CACHE_PREFIX + VERSION;
var OFFLINE_URL = "/offline.html";

/* Small, stable-url, brand-critical files warmed at install so the offline page
 * works on the very first offline visit. Icons are included because a home
 * screen install fetches them directly (not through the page). */
var PRECACHE_URLS = [
  OFFLINE_URL,
  "/assets/favicon.ico",
  "/assets/icon-192.png",
  "/assets/icon-512.png",
  "/assets/icon-maskable-512.png",
  "/assets/apple-touch-icon.png"
];

/* Bound the runtime asset cache. Old entries are never requested again (their
 * ?v= is gone), so this is pure eviction - nothing an open session depends on
 * is removed before it is superseded. */
var MAX_STATIC_ENTRIES = 80;

/* A navigation that hasn't answered by now is treated as unreachable and gets
 * the offline page. Long enough that a slow-but-working connection still loads
 * the app; short enough that a dead server doesn't hang the home-screen launch. */
var NAVIGATION_TIMEOUT_MS = 8000;

/* ---------------------------------------------------------------- install */

self.addEventListener("install", function (event) {
  event.waitUntil(
    (async function () {
      var cache = await caches.open(STATIC_CACHE);
      // allSettled: one missing/blocked file must not abort the whole install
      // and leave the app without a worker.
      await Promise.allSettled(
        PRECACHE_URLS.map(function (url) {
          return cache.add(new Request(url, { cache: "reload" }));
        })
      );
      // Activate immediately: this worker only adds an offline fallback and a
      // cache for content-addressed assets, so taking over the existing page is
      // safe (nothing the open document is running gets swapped underneath it -
      // its scripts are already executing).
      await self.skipWaiting();
    })()
  );
});

/* --------------------------------------------------------------- activate */

self.addEventListener("activate", function (event) {
  event.waitUntil(
    (async function () {
      // Drop caches from previous versions of THIS worker only. Anything not
      // carrying our prefix belongs to someone else and is left alone.
      var names = await caches.keys();
      await Promise.all(
        names
          .filter(function (name) {
            return name.indexOf(CACHE_PREFIX) === 0 && name !== STATIC_CACHE;
          })
          .map(function (name) {
            return caches.delete(name);
          })
      );
      await self.clients.claim();
    })()
  );
});

/* ------------------------------------------------------------------ fetch */

self.addEventListener("fetch", function (event) {
  var request = event.request;

  // Never touch non-GET traffic: the worker must not be in the path of writes,
  // logins or CSRF-protected calls.
  if (request.method !== "GET") return;

  var url;
  try {
    url = new URL(request.url);
  } catch (err) {
    return;
  }

  // Same-origin only. No external resource is cached (the app loads none, and
  // caching third-party origins would be a privacy and staleness problem).
  if (url.origin !== self.location.origin) return;

  // Authenticated API: completely untouched (see the header comment).
  if (url.pathname.indexOf("/api/") === 0) return;

  if (request.mode === "navigate") {
    event.respondWith(networkFirstNavigation(request));
    return;
  }

  if (url.pathname.indexOf("/assets/") === 0) {
    event.respondWith(networkFirstAsset(request));
    return;
  }

  // Anything else: let the browser handle it exactly as it would without us.
});

/* --------------------------------------------------------------- strategy */

async function networkFirstNavigation(request) {
  try {
    return await fetchWithTimeout(request, NAVIGATION_TIMEOUT_MS);
  } catch (err) {
    var cached = await caches.match(OFFLINE_URL, { cacheName: STATIC_CACHE });
    if (cached) return cached;
    // offline.html missing from the cache (e.g. install raced a failure):
    // still answer with something honest instead of a browser error page.
    return new Response(
      "<!doctype html><meta charset=utf-8><title>Offline</title>" +
        "<p style=\"font:16px system-ui;padding:2rem\">wine-db can't reach the server. " +
        "Check your connection and <a href=\"/\">try again</a>.</p>",
      { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } }
    );
  }
}

async function networkFirstAsset(request) {
  var cache = await caches.open(STATIC_CACHE);
  try {
    // {cache: "no-cache"} = revalidate with the server every time (a 304 costs
    // one small request and no body), so a changed file is picked up on the very
    // next load. This is what the server's own Cache-Control: no-cache asked for
    // and what the worker used to override.
    var response = await fetch(request, { cache: "no-cache" });
    if (response && response.status === 200 && response.type === "basic") {
      await cache.put(request, response.clone());
      await trimCache(cache);
    }
    return response;
  } catch (err) {
    // Network unreachable: fall back to the last good copy, if we have one.
    var hit = await cache.match(request);
    if (hit) return hit;
    throw err;
  }
}

async function fetchWithTimeout(request, ms) {
  var controller = new AbortController();
  var timer = setTimeout(function () {
    controller.abort();
  }, ms);
  try {
    return await fetch(request, { signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

/* Evict oldest entries once the cache exceeds MAX_STATIC_ENTRIES. Cache.keys()
 * returns insertion order, so the front of the list is what goes. */
async function trimCache(cache) {
  var keys = await cache.keys();
  if (keys.length <= MAX_STATIC_ENTRIES) return;
  for (var i = 0; i < keys.length - MAX_STATIC_ENTRIES; i++) {
    await cache.delete(keys[i]);
  }
}
