// Only for notifications: phones show a page's notifications through a service worker. Nothing is cached.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || self.registration.scope;
  e.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const here = open.find((c) => c.url.startsWith(self.registration.scope));
    if (here) { await here.focus(); return here.navigate(url).catch(() => {}); }
    return self.clients.openWindow(url);
  })());
});
