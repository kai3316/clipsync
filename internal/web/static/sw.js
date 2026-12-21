/* ═══════════════════════════════════════════════════════════════════
   ClipSync Service Worker
   Minimal app-shell cache for the SPA dashboard.

   Strategy:
     - Navigations (the HTML document): network-first, cache fallback.
     - Static shell assets (js/css/vendor/components/locales/manifest/icons):
       cache-first, network on miss.
     - API and WebSocket requests are never intercepted.

   Token handling: the server injects the auth token into the HTML document
   and every request URL carries `?token=...`.  The HTML is therefore NEVER
   written to Cache Storage (a cached copy would persist a reusable
   credential on the device, in both key and body, and survive a token
   rotation); offline navigations get a small self-contained notice instead.
   Static assets are token-independent, are cached only on a successful
   response, and are stored under their token-less pathname so the cache
   keys do not retain the secret either.
   ═══════════════════════════════════════════════════════════════════ */

'use strict';

// v3: the version bump purges v2 caches, which may hold token-bearing HTML
// documents (and token-suffixed asset keys) from the old navigation cache.
var CACHE = 'clipsync-shell-v3';

// Shown when a navigation cannot reach the server and no cached shell exists.
// Self-contained (no external assets) and deliberately contains no token.
var OFFLINE_PAGE = '<!doctype html><html lang="en"><head><meta charset="utf-8">' +
  '<meta name="viewport" content="width=device-width,initial-scale=1">' +
  '<title>ClipSync — offline</title>' +
  '<style>html,body{margin:0;height:100%;background:#0A0E1E;color:#e8ecf7;' +
  'font:15px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif;display:flex;' +
  'align-items:center;justify-content:center}main{max-width:320px;text-align:center;padding:24px}' +
  'h1{font-size:18px;margin:0 0 8px}p{margin:0;color:#9aa6c4}</style></head>' +
  '<body><main><h1>ClipSync 暂时无法连接</h1>' +
  '<p>电脑上的服务没有响应，或当前设备不在同一网络。请确认电脑端 ClipSync 正在运行后重试。</p>' +
  '<p>ClipSync is offline. Make sure the computer is running ClipSync and on the same network, then retry.</p>' +
  '</main></body></html>';

self.addEventListener('install', function () {
  // No precaching: we only cache what the page actually loaded successfully,
  // so token-auth quirks can't fill the cache with 403 bodies.
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys()
      .then(function (keys) {
        return Promise.all(keys.filter(function (k) { return k !== CACHE; })
          .map(function (k) { return caches.delete(k); }));
      })
      .then(function () { return self.clients.claim(); })
  );
});

function isShellAsset(pathname) {
  return pathname === '/manifest.json' ||
    pathname === '/icon-192.png' ||
    pathname === '/icon-512.png' ||
    pathname.indexOf('/js/') === 0 ||
    pathname.indexOf('/css/') === 0 ||
    pathname.indexOf('/vendor/') === 0 ||
    pathname.indexOf('/components/') === 0 ||
    pathname.indexOf('/locales/') === 0;
}

self.addEventListener('fetch', function (event) {
  var request = event.request;
  if (request.method !== 'GET') return;

  var url;
  try { url = new URL(request.url); } catch (e) { return; }
  if (url.origin !== self.location.origin) return;
  if (url.pathname.indexOf('/api/') === 0 || url.pathname === '/ws') return;

  // HTML document — network-first, fall back to the cached shell offline.
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request)
        .then(function (response) {
          // Never cached: this document carries the auth token in its body
          // and its URL.  See the header comment.
          return response;
        })
        .catch(function () {
          // Each step returns a real Response: an undefined result from the
          // old `hit || caches.match('/index.html') || caches.match('/')`
          // chain made respondWith reject and left the browser's own network
          // error page instead of the offline notice.
          return caches.match(request)
            .then(function (hit) { return hit || caches.match('/index.html'); })
            .then(function (hit) { return hit || caches.match('/'); })
            .then(function (hit) {
              return hit || new Response(OFFLINE_PAGE, {
                status: 503,
                statusText: 'Offline',
                headers: {
                  'Content-Type': 'text/html; charset=utf-8',
                  'Cache-Control': 'no-store'
                }
              });
            });
        })
    );
    return;
  }

  // Static shell asset — network-first, fall back to the cache only offline.
  // The server is local (127.0.0.1), so the extra round-trip is negligible,
  // and an in-place app update immediately serves the fresh JS/CSS instead of
  // an indefinitely-stale cached copy (the "still the quickpaste page after
  // update" bug was cache-first feeding old components forever).
  if (isShellAsset(url.pathname)) {
    // Token-less cache key: the asset's bytes do not depend on the token, so
    // there is no reason to keep a reusable credential in Cache Storage.
    var assetKey = new Request(url.origin + url.pathname);
    event.respondWith(
      fetch(request)
        .then(function (response) {
          if (response.ok) {
            caches.open(CACHE).then(function (cache) { cache.put(assetKey, response.clone()); });
          }
          return response;
        })
        .catch(function () {
          return caches.match(assetKey).then(function (hit) {
            return hit || Response.error();
          });
        })
    );
  }
  // Everything else (downloads, QR data, …) is left to the browser.
});
