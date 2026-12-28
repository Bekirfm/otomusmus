const CACHE_NAME = 'isparta-otobus-v3';
const PRECACHE_URLS = ['./', './index.html', './data/static_cache.json'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key)))
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  const path = url.pathname;

  // Live bus locations: Network-First, fallback to cached canonical copy
  if (path.endsWith('/data/live.json')) {
    event.respondWith(
      fetch(request, { cache: 'no-store' })
        .then((response) => {
          if (response.ok) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put('./data/live.json', clone));
          }
          return response;
        })
        .catch(() => caches.match('./data/live.json'))
    );
    return;
  }

  // Static routes/stops/schedule: Stale-While-Revalidate
  if (path.endsWith('/data/static_cache.json')) {
    event.respondWith(
      caches.open(CACHE_NAME).then((cache) =>
        cache.match('./data/static_cache.json').then((cached) => {
          const networkPromise = fetch(request)
            .then((response) => {
              if (response.ok) {
                cache.put('./data/static_cache.json', response.clone());
              }
              return response;
            })
            .catch(() => cached);
          return cached || networkPromise;
        })
      )
    );
    return;
  }

  // App shell: Network-First with cache fallback
  event.respondWith(
    fetch(request)
      .then((response) => {
        if (response.ok) {
          const clone = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
        }
        return response;
      })
      .catch(() => caches.match(request).then((res) => res || caches.match('./index.html')))
  );
});
