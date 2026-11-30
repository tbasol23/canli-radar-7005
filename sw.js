// Minimal PWA Service Worker (iOS Safari & Android Chrome Ana Ekrana Ekle uyumlu)
self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", (event) => {
  // Canlı finansal verileri her zaman ağdan taze çeker
  event.respondWith(fetch(event.request));
});
