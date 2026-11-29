// Minimal service worker: makes the dashboard installable. It caches nothing,
// so prices and trades always go live to the bridge.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
