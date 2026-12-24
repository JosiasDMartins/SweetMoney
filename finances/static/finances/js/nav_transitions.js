/**
 * nav_transitions.js - Smooth navigation progress bar, fallback fade & sidebar hover prefetch
 * CSP compliant (no inline scripts or speculationrules)
 * Version: 20261223-001
 */

(function () {
    'use strict';

    const SKIP_PATH_RE = /\/(logout|download-backup)\//i;
    const supportsViewTransitions =
        typeof CSS !== 'undefined' &&
        typeof CSS.supports === 'function' &&
        CSS.supports('view-transition-name', 'app-main');
    const prefersReducedMotion =
        window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    let progressBar = null;
    let showTimer = null;
    let prefetchTimer = null;
    const prefetched = new Set();

    function getProgressBar() {
        if (!progressBar) {
            progressBar = document.getElementById('nav-progress-bar');
            if (!progressBar && document.body) {
                progressBar = document.createElement('div');
                progressBar.id = 'nav-progress-bar';
                progressBar.setAttribute('aria-hidden', 'true');
                document.body.appendChild(progressBar);
            }
        }
        return progressBar;
    }

    function resetProgressBar() {
        if (showTimer) {
            clearTimeout(showTimer);
            showTimer = null;
        }
        if (progressBar) {
            progressBar.classList.remove('is-loading', 'is-finishing');
        }
    }

    function isInternalNavigationLink(anchor) {
        if (!anchor || !anchor.href) return false;
        if (anchor.hasAttribute('download')) return false;
        const target = anchor.getAttribute('target');
        if (target && target !== '_self') return false;
        const rawHref = anchor.getAttribute('href') || '';
        if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('javascript:')) return false;

        let url;
        try {
            url = new URL(anchor.href, window.location.href);
        } catch (e) {
            return false;
        }
        if (url.origin !== window.location.origin) return false;
        if (SKIP_PATH_RE.test(url.pathname)) return false;
        if (
            url.pathname === window.location.pathname &&
            url.search === window.location.search &&
            url.hash
        ) {
            return false;
        }
        return url;
    }

    // Delayed top progress bar on internal link clicks
    document.addEventListener('click', function (event) {
        if (event.defaultPrevented) return;
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
            return;
        }
        const anchor = event.target && event.target.closest ? event.target.closest('a[href]') : null;
        const url = isInternalNavigationLink(anchor);
        if (!url) return;

        resetProgressBar();
        showTimer = setTimeout(function () {
            const bar = getProgressBar();
            if (bar) {
                bar.classList.add('is-loading');
            }
        }, 100);
    });

    // bfcache-safe cleanup
    window.addEventListener('pageshow', resetProgressBar);

    // Fallback subtle fade-in for browsers without Cross-Document View Transitions
    if (!supportsViewTransitions && !prefersReducedMotion) {
        const mainEl = document.getElementById('app-main');
        if (mainEl) {
            mainEl.classList.add('main-fade-in');
        }
    }

    // Optional debounced prefetch on sidebar link hover
    const sidebar = document.getElementById('mobile-sidebar');
    if (sidebar) {
        sidebar.addEventListener('pointerenter', function (event) {
            const anchor = event.target && event.target.closest ? event.target.closest('a[href]') : null;
            const url = isInternalNavigationLink(anchor);
            if (!url) return;
            const href = url.href;
            if (href === window.location.href || prefetched.has(href)) return;

            if (prefetchTimer) clearTimeout(prefetchTimer);
            prefetchTimer = setTimeout(function () {
                if (prefetched.has(href)) return;
                prefetched.add(href);
                const link = document.createElement('link');
                link.rel = 'prefetch';
                link.as = 'document';
                link.href = href;
                document.head.appendChild(link);
            }, 65);
        }, true);

        sidebar.addEventListener('pointerleave', function () {
            if (prefetchTimer) {
                clearTimeout(prefetchTimer);
                prefetchTimer = null;
            }
        }, true);
    }
})();
