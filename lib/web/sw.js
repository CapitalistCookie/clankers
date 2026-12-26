// sw.js — Clanker PWA Service Worker for 1-tap encrypted Web Push via ntfy.
'use strict';

self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
  let raw = {};
  if (event.data) {
    try {
      raw = event.data.json() || {};
    } catch (e) {
      raw = { event: 'message', title: 'Clanker', message: event.data.text() };
    }
  }
  const data = (raw && typeof raw.message === 'object' && raw.message !== null) ? raw.message : raw;
  const ev = data.event || raw.event || 'message';
  const seqOrId = data.sequence_id || data.message_id || data.id || raw.sequence_id || raw.message_id;

  if (ev === 'message_delete' || ev === 'message_clear') {
    if (!seqOrId || !self.registration.getNotifications) return;
    event.waitUntil(
      self.registration.getNotifications({ tag: String(seqOrId) }).then((list) => {
        (list || []).forEach((n) => n.close());
      })
    );
    return;
  }

  if (ev !== 'message') return;

  const prio = Number(data.priority) || 3;
  const title = data.title || data.topic || 'Clanker';
  const body = typeof data.message === 'string' ? data.message : '';
  const tag = String(seqOrId || 'clanker');
  const url = data.click || '/';

  event.waitUntil(
    self.registration.showNotification(title, {
      body: body,
      tag: tag,
      icon: '/vendor/icon-192.png',
      badge: '/vendor/icon-192.png',
      silent: prio <= 2,
      renotify: prio >= 3,
      data: { url: url },
    })
  );
});

self.addEventListener('notificationclick', (event) => {
  if (event.notification && typeof event.notification.close === 'function') {
    event.notification.close();
  }
  const rawUrl = (event.notification && event.notification.data && event.notification.data.url) || '/';
  let targetUrl = rawUrl;
  try {
    const parsed = new URL(rawUrl, self.location.origin);
    if (parsed.origin === self.location.origin) {
      targetUrl = parsed.pathname + parsed.search + parsed.hash;
    }
  } catch (e) {}

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
      for (const client of (windowClients || [])) {
        try {
          const cUrl = new URL(client.url, self.location.origin);
          if (cUrl.origin === self.location.origin && !cUrl.pathname.startsWith('/auth/')) {
            if (typeof client.postMessage === 'function') {
              client.postMessage({ type: 'clanker-open-session', url: targetUrl });
            }
            if (typeof client.focus === 'function') {
              return Promise.resolve(client.focus()).catch(() => client);
            }
            return client;
          }
        } catch (e) {}
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return null;
    })
  );
});
