// Outlier Intelligence Engine service worker.
//
// Deliberately minimal caching: this app polls /api/dashboard every 30s and
// has a live breakout scanner — a cached stale API response would actively
// mislead, not just feel slow. So caching is scoped to exactly the app-shell
// HTML documents (dashboard/channel/video), stale-while-revalidate (instant
// load from cache, silently refetched in the background for next time).
// Everything else — every /api/* call, /auth/*, /explain-interest, POSTs,
// fonts, anything not GET to one of the three app pages — is left
// completely unintercepted and goes straight to the network, same as if
// this service worker didn't exist.
const CACHE_NAME = "oie-shell-v1";
const SHELL_PATTERN = /^\/(dashboard|channel\/[^/]+|video\/[^/]+)$/;

self.addEventListener("install", (event) => {
  self.skipWaiting();
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.add("/dashboard")));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((names) =>
      Promise.all(names.filter((n) => n !== CACHE_NAME).map((n) => caches.delete(n)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin || !SHELL_PATTERN.test(url.pathname)) return;

  event.respondWith(
    caches.open(CACHE_NAME).then(async (cache) => {
      const cached = await cache.match(req);
      const network = fetch(req).then((resp) => {
        if (resp.ok) cache.put(req, resp.clone());
        return resp;
      }).catch(() => cached);
      return cached || network;
    })
  );
});

// ---------- web push ----------
self.addEventListener("push", (event) => {
  if (!event.data) return;
  let payload;
  try {
    payload = event.data.json();
  } catch {
    payload = { title: "Outlier Intelligence Engine", body: event.data.text() };
  }
  const url = payload.url || "/dashboard";
  event.waitUntil(
    self.registration.showNotification(payload.title || "New breakout", {
      body: payload.body || "",
      icon: "/static/icons/icon-192.png",
      badge: "/static/icons/icon-192.png",
      data: { url },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = event.notification.data && event.notification.data.url ? event.notification.data.url : "/dashboard";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if (client.url.endsWith(url) && "focus" in client) return client.focus();
      }
      return self.clients.openWindow(url);
    })
  );
});
