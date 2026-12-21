const CACHE_VERSION = "v2";
const CACHE_NAME = `cnr-medi-allert-shell-${CACHE_VERSION}`;

const APP_SHELL_URLS = [
  "/",
  "/offline",
  "/static/style.css",
  "/static/app.js",
  "/static/manifest.webmanifest",
  "/static/cnr-care-notification-reminder.png",
  "/static/cnr-icon-192.png",
  "/static/cnr-icon-512.png",
  "/static/favicon.svg",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(APP_SHELL_URLS))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys
          .filter((key) => key !== CACHE_NAME)
          .map((key) => caches.delete(key)),
      ))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return;
  if (url.pathname === "/service-worker.js") return;

  const isNavigation = request.mode === "navigate"
    || (request.headers.get("accept") || "").includes("text/html");

  if (isNavigation) {
    event.respondWith(
      caches.match(request, { ignoreSearch: true })
        .then((cached) => {
          if (cached) return cached;
          return fetch(request)
            .then((response) => {
              if (response.ok) {
                const clone = response.clone();
                caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
              }
              return response;
            })
            .catch(() => caches.match("/offline"));
        }),
    );
    return;
  }

  // Cache-first for app shell static assets (CSS, JS, icons, manifest)
  event.respondWith(
    caches.match(request)
      .then((cached) => {
        if (cached) return cached;
        return fetch(request).then((response) => {
          if (response.ok && url.pathname.startsWith("/static/")) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
          }
          return response;
        });
      }),
  );
});

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch {
    payload = {};
  }
  const doseId = Number(payload.dose_id);
  event.waitUntil(self.registration.showNotification(
    payload.title || "Medicine reminder",
    {
      body: payload.body || "A confirmed medicine reminder is due.",
      tag: `medialert-dose-${doseId}`,
      renotify: false,
      data: { doseId },
      actions: [
        { action: "taken", title: "I'VE TAKEN IT" },
        { action: "snooze", title: "Snooze 5 min" },
        { action: "skipped", title: "Skip" },
      ],
    },
  ));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const doseId = Number(event.notification.data?.doseId);
  if (event.action && doseId) {
    const request = event.action === "snooze"
      ? fetch(`/api/doses/${doseId}/snooze`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ minutes: 5 }),
      })
      : fetch(`/api/doses/${doseId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: event.action }),
      });
    event.waitUntil(request.then(() => self.clients.openWindow("/")));
    return;
  }
  event.waitUntil(self.clients.openWindow("/"));
});
