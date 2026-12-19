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
        { action: "taken", title: "Taken" },
        { action: "snooze", title: "Snooze 10 min" },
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
        body: JSON.stringify({ minutes: 10 }),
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
