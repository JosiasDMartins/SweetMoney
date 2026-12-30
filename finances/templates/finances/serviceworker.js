// Service Worker for SweetMoney PWA
// Version: {{ db_version }}
// App Version: {{ app_version }}
// Purpose: Cache-first static assets for instant navigation, Network-only HTML pages
// IMPORTANT: HTML pages are NEVER cached - always fetched from server to ensure updates

const CACHE_VERSION = 'sweetmoney-cache-v{{ cache_version }}';
const SERVER_VERSION = '{{ db_version }}';

const CACHE_ASSETS = [
    '/static/finances/fonts/MaterialSymbolsOutlined.woff2',
    '/static/finances/fonts/Manrope-400.ttf',
    '/static/finances/fonts/Manrope-600.ttf',
    '/static/finances/fonts/Manrope-700.ttf',
    '/static/finances/images/logo.png',
    '/static/finances/images/favicons/android-chrome-192x192.png',
    '/static/finances/images/favicons/android-chrome-512x512.png',
    '/static/finances/images/favicons/apple-touch-icon.png',
    '/offline/',  // Offline page only
];

// Install event - cache essential assets
self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(CACHE_VERSION)
            .then((cache) => {
                return cache.addAll(CACHE_ASSETS);
            })
            .then(() => {
                return self.skipWaiting();
            })
            .catch((error) => {
                console.error('[ServiceWorker] Install failed:', error);
            })
    );
});

// Activate event - clean up old caches AGGRESSIVELY & enable Navigation Preload
self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys()
            .then((cacheNames) => {
                const deletePromises = cacheNames.map((cacheName) => {
                    if (cacheName !== CACHE_VERSION) {
                        return caches.delete(cacheName);
                    }
                    return Promise.resolve();
                });
                return Promise.all(deletePromises);
            })
            .then(() => {
                if (self.registration && self.registration.navigationPreload) {
                    return self.registration.navigationPreload.disable().catch(() => {});
                }
                return undefined;
            })
            .then(() => {
                return self.clients.claim();
            })
    );
});

// Fetch event - Network-only HTML, Cache-first /static/ assets
self.addEventListener('fetch', (event) => {
    const { request } = event;
    const url = new URL(request.url);

    // Skip non-GET requests and non-http(s)
    if (request.method !== 'GET' || !url.protocol.startsWith('http')) {
        return;
    }

    // Only handle same-origin requests
    if (url.origin !== self.location.origin) {
        return;
    }

    // CRITICAL: NEVER cache HTML pages - always fetch from server
    if (request.mode === 'navigate' && !url.pathname.startsWith('/static/')) {
        event.respondWith(
            fetch(request).catch((err) => {
                console.warn('[ServiceWorker] Navigation fetch failed:', err);
                return caches.match('/offline/').then((res) => res || Response.error());
            })
        );
        return;
    }

    // Do not intercept dynamic API / non-static requests
    if (!url.pathname.startsWith('/static/')) {
        return;
    }

    // Static assets (including ?v= versioned JS/CSS, fonts, images): Cache-First
    // Version query strings (?v=...) bust individual file updates, and CACHE_VERSION
    // purges old caches automatically on release activation.
    event.respondWith(
        caches.match(request).then((cachedResponse) => {
            if (cachedResponse) {
                return cachedResponse;
            }
            return fetch(request).then((response) => {
                const contentType = (response && response.headers ? response.headers.get('content-type') || '' : '').toLowerCase();
                if (response && response.status === 200 && !response.redirected && !contentType.includes('text/html')) {
                    const responseClone = response.clone();
                    caches.open(CACHE_VERSION).then((cache) => {
                        cache.put(request, responseClone);
                    });
                }
                return response;
            });
        })
    );
});

// Message event - handle messages from clients
self.addEventListener('message', (event) => {
    if (event.data && event.data.type === 'SKIP_WAITING') {
        self.skipWaiting();
    }
});
