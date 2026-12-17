// Minimal service worker: precache the app shell so the PWA installs + opens offline.
// The webhook API (/search, /probe, /add, /status, /retry) is never cached or even touched here.
// NOTE: bump VERSION (and APP_VERSION in app.js) on every shell change.
const VERSION = "4";
const CACHE = "travelgrabber-pwa-v" + VERSION;
const SHELL = ["./", "./index.html", "./app.js", "./manifest.webmanifest", "./icon.svg", "./apple-touch-icon.png"];
const SHELL_URLS = new Set(SHELL.map((u) => new URL(u, self.location).href));

self.addEventListener("install", (e) => {
  // "reload" skips the browser's HTTP cache, which would otherwise hand us the previous deploy.
  e.waitUntil(caches.open(CACHE)
    .then((c) => c.addAll(SHELL.map((u) => new Request(u, { cache: "reload" }))))
    .then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  // Cache storage is shared by everything on this origin — only remove our own old caches.
  e.waitUntil(caches.keys().then((ks) =>
    Promise.all(ks.filter((k) => k.startsWith("travelgrabber-") && k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("message", (e) => {
  if (e.data === "version" && e.source) e.source.postMessage({ version: VERSION });
});
self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  const bare = url.origin + url.pathname;           // "?url=…" share links all mean the same page
  if (!SHELL_URLS.has(bare)) return;
  // Network-first, revalidating, so a redeploy shows up at once; cache is the offline fallback.
  const offline = () => caches.open(CACHE).then((c) => c.match(bare));
  e.respondWith(fetch(req, { cache: "no-cache" }).then((res) => {
    if (res.ok) {
      const copy = res.clone();
      // Stored without the query, so shared links don't pile up in the cache.
      e.waitUntil(caches.open(CACHE).then((c) => c.put(bare, copy)).catch(() => {}));
      return res;
    }
    return offline().then((hit) => hit || res);     // don't cache (or prefer) an error page
  }).catch(() => offline().then((hit) => hit || Response.error())));
});
