// Shows the dashboard's notifications and opens the Questions tab when one is clicked (#152). It exists because
// Chrome on Android only allows notifications through a service worker. It has no fetch handler on purpose: it must
// never serve a stale dashboard.
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const tabs = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const tab = tabs.find((t) => t.visibilityState === "visible") ?? tabs[0];
    if (!tab) return self.clients.openWindow("/?view=dashboard&tab=questions");
    tab.postMessage({ type: "open-questions" });
    return tab.focus();
  })());
});
