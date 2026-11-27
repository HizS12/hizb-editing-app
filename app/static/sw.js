// Service worker: shows "your edit is ready" notifications sent by the laptop, and opens the app
// when one is tapped. (Notifications on iPhone need the app added to the Home Screen first.)
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch { data = { title: "UGC Editor", body: event.data && event.data.text() }; }
  event.waitUntil(self.registration.showNotification(data.title || "UGC Editor", {
    body: data.body || "", tag: data.tag || "ugc", icon: "/icon.png", badge: "/icon.png", data: { url: data.url || "/" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const c of all) { if ("focus" in c) { c.postMessage("refresh"); return c.focus(); } }
    return self.clients.openWindow((event.notification.data && event.notification.data.url) || "/");
  })());
});
