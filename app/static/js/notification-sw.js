/* Central SULTAAN EMS Web Push worker. Keep this file dependency-free. */
self.addEventListener('install', function (event) {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', function (event) {
  var payload = {};
  try { payload = event.data ? event.data.json() : {}; } catch (_) {}
  var title = payload.title || 'SULTAAN EMS';
  var options = {
    body: payload.message || 'Waxaad heshay ogeysiis cusub.',
    icon: '/static/images/taysiir-school-notification-icon-192.png?v=20261204-2',
    badge: '/static/images/taysiir-school-notification-badge-96.png?v=20261204-3',
    tag: 'sultaan-notification-' + String(payload.id || 'general') + '-' + String(payload.revision || 1),
    renotify: true,
    data: { url: payload.url || '/' },
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  var target = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (clients) {
      for (var i = 0; i < clients.length; i += 1) {
        if ('focus' in clients[i]) {
          clients[i].navigate(target);
          return clients[i].focus();
        }
      }
      return self.clients.openWindow(target);
    })
  );
});
