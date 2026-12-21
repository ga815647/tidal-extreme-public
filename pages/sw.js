'use strict';
const scope = self.registration.scope;
const prefix = 'extreme-home:' + encodeURIComponent(scope) + ':';
// Bump when any file in the offline shell changes.
const cacheName = prefix + '2';
const shell = ['index.html', 'home.js', 'home.css', 'manifest.webmanifest', 'extreme-64.png',
  'extreme-192.png', 'extreme-512.png', 'extreme-maskable-512.png'].map(file => new URL(file, scope).href);

self.addEventListener('install', event => event.waitUntil((async () => {
  const files = await Promise.all(shell.map(async url => {
    const r = await fetch(url, { cache: 'reload', redirect: 'error' });
    const html = r.headers.get('content-type')?.includes('text/html');
    if (!r.ok || r.type !== 'basic' || html !== (url === shell[0])) throw Error('Shell asset unavailable');
    return r;
  }));
  const cache = await caches.open(cacheName);
  await Promise.all(files.map((r,i) => cache.put(shell[i],r)));
  await self.skipWaiting();
})()));
self.addEventListener('activate', event => event.waitUntil((async () => {
  for (const key of await caches.keys()) {
    if (key.startsWith(prefix) && key !== cacheName) await caches.delete(key);
  }
  await self.clients.claim();
})()));
self.addEventListener('fetch', event => {
  const url = event.request.url === scope ? shell[0] : event.request.url;
  if (event.request.method !== 'GET' || !shell.includes(url)) return;
  event.respondWith(caches.open(cacheName).then(async cache =>
    (await cache.match(url)) || fetch(event.request)));
});
