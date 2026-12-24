/**
 * nav_transitions.js - Smooth navigation progress bar, fallback fade & opt-in SMRouter partial navigation
 * CSP compliant (no inline scripts or speculationrules)
 * Version: 20261224-001 - Removed hover prefetch (v2.0 scale), added opt-in Dashboard <-> FlowGroup partial router
 */

(function () {
    'use strict';

    const SKIP_PATH_RE = /\/(logout|download-backup)\//i;
    const PARTIAL_ROUTES = [
        { pageId: 'dashboard', pattern: /^\/$/ },
        { pageId: 'flowgroup', pattern: /^\/flow-group\/\d+\/edit\/$/ },
        { pageId: 'investments', pattern: /^\/investments\/$/ },
        { pageId: 'shoplist_dashboard', pattern: /^\/lists\/$/ },
        { pageId: 'shoplist', pattern: /^\/list\/\d+\/edit\/$/ },
        { pageId: 'bank_reconciliation', pattern: /^\/bank-reconciliation\/$/ },
        { pageId: 'simulations', pattern: /^\/simulations\/$/ },
        { pageId: 'simulation_dashboard', pattern: /^\/simulations\/\d+\/$/ },
        { pageId: 'simulation_flow_group', pattern: /^\/simulations\/\d+\/flow-group\/\d+\/$/ },
    ];
    const PERIOD_AWARE_SIDEBAR_PATHS = new Set(['/', '/investments/', '/bank-reconciliation/', '/settings/']);
    const supportsViewTransitions =
        typeof CSS !== 'undefined' &&
        typeof CSS.supports === 'function' &&
        CSS.supports('view-transition-name', 'app-main');
    const prefersReducedMotion =
        window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    let progressBar = null;
    let showTimer = null;
    let activeFetchController = null;
    const loadedScriptPaths = new Set();

    // Seed loadedScriptPaths with scripts already present in the document
    document.querySelectorAll('script[src]').forEach(function (el) {
        try {
            loadedScriptPaths.add(new URL(el.src, window.location.href).pathname);
        } catch (e) {}
    });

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

    function startProgressBar() {
        resetProgressBar();
        showTimer = setTimeout(function () {
            const bar = getProgressBar();
            if (bar) {
                bar.classList.add('is-loading');
            }
        }, 100);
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

    function matchPartialRoute(pathname) {
        for (let i = 0; i < PARTIAL_ROUTES.length; i++) {
            if (PARTIAL_ROUTES[i].pattern.test(pathname)) {
                return PARTIAL_ROUTES[i].pageId;
            }
        }
        return null;
    }

    function isInternalNavigationLink(anchor) {
        if (!anchor || !anchor.href) return false;
        if (anchor.hasAttribute('download')) return false;
        if (anchor.hasAttribute('data-no-partial')) return false;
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

    function loadScriptOnce(scriptEl) {
        return new Promise(function (resolve, reject) {
            let srcUrl;
            try {
                srcUrl = new URL(scriptEl.getAttribute('src'), window.location.href);
            } catch (e) {
                resolve();
                return;
            }
            if (loadedScriptPaths.has(srcUrl.pathname)) {
                resolve();
                return;
            }
            const tag = document.createElement('script');
            tag.src = scriptEl.getAttribute('src');
            tag.async = false;
            tag.onload = function () {
                loadedScriptPaths.add(srcUrl.pathname);
                resolve();
            };
            tag.onerror = function () {
                reject(new Error('Failed to load script: ' + srcUrl.pathname));
            };
            document.body.appendChild(tag);
        });
    }

    function syncBaseConfigDataset(incomingDoc) {
        const cur = document.getElementById('base-config');
        const next = incomingDoc.getElementById('base-config');
        if (!cur || !next) return;
        Array.from(next.attributes).forEach(function (attr) {
            if (attr.name.startsWith('data-')) {
                cur.setAttribute(attr.name, attr.value);
            }
        });
    }

    function syncHeaderPartial(incomingDoc) {
        const curHeader = document.getElementById('app-header');
        const nextHeader = incomingDoc.getElementById('app-header');
        if (!curHeader || !nextHeader) return;

        // Keep #app-header mounted so notifications.js and menu button listeners stay attached.
        curHeader.className = nextHeader.className;

        const curControls = document.getElementById('header-period-controls');
        const nextControls = incomingDoc.getElementById('header-period-controls');
        if (curControls && nextControls) {
            curControls.innerHTML = nextControls.innerHTML;
            if (window.uiComponents && typeof window.uiComponents.closePeriodDropdown === 'function') {
                window.uiComponents.closePeriodDropdown();
            }
            return;
        }

        const curMenu = document.getElementById('period-dropdown-menu');
        const nextMenu = incomingDoc.getElementById('period-dropdown-menu');
        if (curMenu && nextMenu) {
            curMenu.innerHTML = nextMenu.innerHTML;
            curMenu.classList.add('hidden');
        }

        const curPeriodLabel = curHeader.querySelector('#current-period-label, [data-period-label]');
        const nextPeriodLabel = nextHeader.querySelector('#current-period-label, [data-period-label]');
        if (curPeriodLabel && nextPeriodLabel) {
            curPeriodLabel.textContent = nextPeriodLabel.textContent;
        }
    }

    function resolveSidebarSectionPath(pathname) {
        if (/^\/list\/\d+\/edit\/$/.test(pathname) || pathname === '/list/new/') return '/lists/';
        if (/^\/simulations\/\d+/.test(pathname)) return '/simulations/';
        if (/^\/investments\/\d+\/$/.test(pathname)) return '/investments/';
        if (/^\/flow-group\/\d+\/edit\/$/.test(pathname)) return '/';
        return pathname;
    }

    function syncSidebarState(targetUrl) {
        const sidebar = document.getElementById('mobile-sidebar');
        if (!sidebar) return;
        const period = targetUrl.searchParams.get('period');
        const activeSection = resolveSidebarSectionPath(targetUrl.pathname);

        // Update Dashboard wrapper + link separately (matches base.html structure)
        const dashLink = sidebar.querySelector('#currency-menu-wrapper a[href]');
        if (dashLink) {
            const dashRow = dashLink.parentElement;
            const dashActive = activeSection === '/';
            if (dashRow) {
                dashRow.classList.toggle('bg-gray-100', dashActive);
                dashRow.classList.toggle('dark:bg-gray-700', dashActive);
                dashRow.classList.toggle('hover:bg-gray-100', !dashActive);
                dashRow.classList.toggle('dark:hover:bg-gray-700', !dashActive);
            }
            dashLink.classList.toggle('text-gray-700', dashActive);
            dashLink.classList.toggle('dark:text-gray-200', dashActive);
            dashLink.classList.toggle('text-gray-600', !dashActive);
            dashLink.classList.toggle('dark:text-gray-400', !dashActive);
        }

        const links = sidebar.querySelectorAll('a[href]');
        links.forEach(function (link) {
            try {
                const linkUrl = new URL(link.href, window.location.href);
                if (linkUrl.origin !== window.location.origin) return;
                if (!link.closest('#currency-menu-wrapper') && !link.hasAttribute('data-action')) {
                    const isActive = linkUrl.pathname === activeSection &&
                        ['/lists/', '/investments/', '/simulations/', '/settings/'].indexOf(linkUrl.pathname) !== -1;
                    if (isActive) {
                        link.classList.add('text-gray-700', 'bg-gray-100', 'dark:bg-gray-700', 'dark:text-gray-200');
                        link.classList.remove('text-gray-600', 'dark:text-gray-400', 'hover:bg-gray-100', 'dark:hover:bg-gray-700');
                    } else if (['/lists/', '/investments/', '/simulations/', '/settings/'].indexOf(linkUrl.pathname) !== -1) {
                        link.classList.remove('text-gray-700', 'bg-gray-100', 'dark:bg-gray-700', 'dark:text-gray-200');
                        link.classList.add('text-gray-600', 'dark:text-gray-400', 'hover:bg-gray-100', 'dark:hover:bg-gray-700');
                    }
                }
                if (period && PERIOD_AWARE_SIDEBAR_PATHS.has(linkUrl.pathname)) {
                    linkUrl.searchParams.set('period', period);
                    link.setAttribute('href', linkUrl.pathname + linkUrl.search);
                }
            } catch (e) {}
        });
    }

    async function performPartialSwap(url, pageId, pushState) {
        if (!window.SMPage) {
            window.location.assign(url.href);
            return;
        }
        if (activeFetchController) {
            try { activeFetchController.abort(); } catch (e) {}
        }
        const controller = new AbortController();
        activeFetchController = controller;
        startProgressBar();

        try {
            const response = await fetch(url.href, {
                method: 'GET',
                credentials: 'same-origin',
                signal: controller.signal,
                headers: {
                    'X-SM-Partial': '1',
                    'X-Requested-With': 'SM-Partial',
                },
            });

            if (activeFetchController !== controller) return;

            if (!response.ok) {
                window.location.assign(url.href);
                return;
            }

            // If server redirected outside opt-in partial routes (e.g. /login/, /post-update/), do full load
            const finalUrl = new URL(response.url || url.href, window.location.href);
            const finalPageId = matchPartialRoute(finalUrl.pathname);
            if (!finalPageId) {
                window.location.assign(finalUrl.href);
                return;
            }

            const html = await response.text();
            if (activeFetchController !== controller) return;

            const parser = new DOMParser();
            const incomingDoc = parser.parseFromString(html, 'text/html');
            const nextMain = incomingDoc.getElementById('app-main');
            const curMain = document.getElementById('app-main');
            const nextExtra = incomingDoc.getElementById('app-extra-js');
            const curExtra = document.getElementById('app-extra-js');
            if (!nextMain || !curMain) {
                window.location.assign(finalUrl.href);
                return;
            }

            // Load any page scripts present in incoming #app-main and #app-extra-js in document order
            const incomingScripts = Array.from(nextMain.querySelectorAll('script[src]'))
                .concat(nextExtra ? Array.from(nextExtra.querySelectorAll('script[src]')) : []);
            for (let i = 0; i < incomingScripts.length; i++) {
                await loadScriptOnce(incomingScripts[i]);
            }
            if (activeFetchController !== controller) return;

            // Remove external script tags from cloned fragments so browser doesn't re-execute them on swap
            incomingScripts.forEach(function (s) { s.remove(); });

            const applyDomSwap = function () {
                if (window.SMPage) {
                    window.SMPage.cleanup();
                }
                curMain.innerHTML = nextMain.innerHTML;
                curMain.className = nextMain.className;
                if (curExtra) {
                    curExtra.innerHTML = nextExtra ? nextExtra.innerHTML : '';
                }
                syncBaseConfigDataset(incomingDoc);
                syncHeaderPartial(incomingDoc);
                syncSidebarState(finalUrl);
                if (incomingDoc.title) {
                    document.title = incomingDoc.title;
                }
                window.scrollTo(0, 0);
                if (pushState) {
                    window.history.pushState({ smPartial: true, pageId: finalPageId }, '', finalUrl.href);
                }
                // Close mobile sidebar if open
                if (window.uiComponents && typeof window.uiComponents.closeSidebar === 'function') {
                    window.uiComponents.closeSidebar();
                }
                if (window.SMPage && window.SMPage.isRegistered(finalPageId)) {
                    window.SMPage.mount(finalPageId);
                } else {
                    window.location.assign(finalUrl.href);
                }
            };

            if (supportsViewTransitions && !prefersReducedMotion && typeof document.startViewTransition === 'function') {
                document.startViewTransition(applyDomSwap);
            } else {
                applyDomSwap();
                if (!prefersReducedMotion) {
                    curMain.classList.remove('main-fade-in');
                    void curMain.offsetWidth;
                    curMain.classList.add('main-fade-in');
                }
            }
        } catch (err) {
            if (err && err.name === 'AbortError') return;
            window.location.assign(url.href);
        } finally {
            if (activeFetchController === controller) {
                activeFetchController = null;
                resetProgressBar();
            }
        }
    }

    const SMRouter = {
        canHandle: function (rawUrl) {
            try {
                const url = new URL(rawUrl, window.location.href);
                if (url.origin !== window.location.origin) return false;
                if (SKIP_PATH_RE.test(url.pathname)) return false;
                return !!matchPartialRoute(url.pathname);
            } catch (e) {
                return false;
            }
        },
        navigate: function (rawUrl, opts) {
            const options = opts || {};
            let url;
            try {
                url = new URL(rawUrl, window.location.href);
            } catch (e) {
                window.location.assign(rawUrl);
                return;
            }
            const pageId = matchPartialRoute(url.pathname);
            const curPageId = matchPartialRoute(window.location.pathname);
            if (!pageId || !curPageId || !window.SMPage) {
                window.location.assign(url.href);
                return;
            }
            performPartialSwap(url, pageId, options.pushState !== false);
        },
        currentPageId: function () {
            return matchPartialRoute(window.location.pathname);
        }
    };

    window.SMRouter = SMRouter;

    // Click interceptor: opt-in partial navigation for Dashboard <-> FlowGroup, progress bar for others
    document.addEventListener('click', function (event) {
        if (event.defaultPrevented) return;
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
            return;
        }
        const anchor = event.target && event.target.closest ? event.target.closest('a[href]') : null;
        const url = isInternalNavigationLink(anchor);
        if (!url) return;

        const targetPageId = matchPartialRoute(url.pathname);
        const currentPageId = matchPartialRoute(window.location.pathname);
        if (targetPageId && currentPageId && window.SMPage && !anchor.hasAttribute('data-no-partial')) {
            if (url.href === window.location.href) {
                event.preventDefault();
                return;
            }
            event.preventDefault();
            performPartialSwap(url, targetPageId, true);
            return;
        }

        startProgressBar();
    });

    // Back / Forward support for partial swaps
    window.addEventListener('popstate', function () {
        const targetPageId = matchPartialRoute(window.location.pathname);
        if (targetPageId && window.SMPage && window.SMPage.isRegistered(targetPageId)) {
            performPartialSwap(new URL(window.location.href), targetPageId, false);
        } else {
            window.location.reload();
        }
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
})();
