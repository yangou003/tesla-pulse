/* Tesla Pulse — Minimal Network-First Service Worker + Hardened iOS Web Push Listener */
'use strict';

const SW_VERSION = 'v20261229g';
const CACHE_NAME = `tesla-pulse-${SW_VERSION}`;

const OFFLINE_HTML = [
  '<!DOCTYPE html>',
  '<html lang="zh-CN">',
  '<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">',
  '<title>Tesla Pulse · 离线</title>',
  '<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#111318;color:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;padding:24px;box-sizing:border-box;text-align:center}button{margin-top:16px;background:#e82127;color:#fff;border:0;border-radius:10px;padding:10px 22px;font-size:15px;font-weight:600}</style>',
  '</head><body><div><h2>当前无法连接到 Tesla Pulse</h2><p style="color:#a1a4ab;font-size:14px">请检查网络连接或服务状态后重试。</p><button onclick="location.reload()">重新加载</button></div></body></html>',
].join('');

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(() => self.skipWaiting()).catch(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  // Never cache /api/* — pure Network-First for HTML & versioned static assets
  let url;
  try {
    url = new URL(req.url);
  } catch (_) {
    return;
  }
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/')) return;

  const isHtmlNav =
    req.mode === 'navigate' ||
    (req.headers.get('accept') || '').includes('text/html');
  const isVersionedAsset =
    url.searchParams.has('v') &&
    /\.(css|js|json|svg|png)$/i.test(url.pathname);

  if (isHtmlNav) {
    event.respondWith(
      fetch(req, { cache: 'no-store' }).catch(
        () =>
          new Response(OFFLINE_HTML, {
            status: 503,
            headers: { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' },
          })
      )
    );
    return;
  }

  if (isVersionedAsset) {
    event.respondWith(
      fetch(req, { cache: 'no-cache' }).catch(() => caches.match(req))
    );
  }
});

// RFC 8291 Web Push notification handler — hardened for iOS Safari 16.4+ / PWA
// Uses ONLY fields 100% supported by WebKit (omits unsupported `renotify` & guarantees no uncaught rejection).
self.addEventListener('push', (event) => {
  event.waitUntil(
    (async () => {
      let payload = {};
      if (event && event.data) {
        try {
          const parsed = event.data.json();
          payload = parsed && typeof parsed === 'object' ? parsed : { body: String(parsed ?? '') };
        } catch (_) {
          try {
            const rawText = event.data.text();
            payload = rawText ? { body: rawText } : {};
          } catch (__) {
            payload = {};
          }
        }
      }

      const title = String(payload.title || 'Tesla Pulse 通知').slice(0, 80);
      const body = String(payload.body || '收到一条新的车辆状态提醒').slice(0, 240);
      const iconUrl = new URL('/static/icons/icon-192.png', self.location.origin).href;
      const targetUrl = typeof payload.url === 'string' && payload.url.startsWith('/') ? payload.url : '/';

      const options = {
        body,
        icon: iconUrl,
        badge: iconUrl,
        tag: String(payload.tag || 'tesla-pulse-general'),
        data: {
          url: targetUrl,
          rule_key: String(payload.rule_key || ''),
        },
      };

      try {
        await self.registration.showNotification(title, options);
      } catch (_) {
        // Fallback minimal call so iOS never revokes subscription on silent push errors
        try {
          await self.registration.showNotification('Tesla Pulse 通知', {
            body,
            data: { url: targetUrl },
          });
        } catch (__) {
          // Swallow safely to prevent unhandled rejection in SW context
        }
      }
    })()
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetPath =
    (event.notification && event.notification.data && event.notification.data.url) || '/';
  let targetUrl;
  try {
    targetUrl = new URL(targetPath, self.location.origin).href;
  } catch (_) {
    targetUrl = self.location.origin + '/';
  }

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if (client.url && client.url.startsWith(self.location.origin)) {
          if (typeof client.postMessage === 'function') {
            client.postMessage({ type: 'NAVIGATE_VIEW', url: targetPath });
          }
          if ('focus' in client) {
            return client.focus();
          }
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});
