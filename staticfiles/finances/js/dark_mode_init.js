/**
 * dark_mode_init.js - Dark mode & DPI scaling initialization to prevent FOUC/reflow
 * CRITICAL: This script MUST run immediately in <head>, before any rendering
 * Version: 20261223-001
 */

(function () {
    'use strict';

    const htmlElement = document.documentElement;
    htmlElement.classList.remove('light');
    const saved = localStorage.getItem('theme');
    const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
    const initial = saved ? saved : (prefersDark ? 'dark' : 'light');
    if (initial === 'dark') {
        htmlElement.classList.add('dark');
    } else {
        htmlElement.classList.remove('dark');
    }
    htmlElement.style.colorScheme = initial;

    // Pre-paint DPI scaling adjustment for Windows 150%+ scaling on FullHD screens
    // Running here prevents the post-DOMContentLoaded 15% zoom snap.
    function adjustForDPIScaling() {
        const dpr = window.devicePixelRatio || 1;
        const screenWidth = window.screen.width * dpr;

        if (dpr >= 1.5 && screenWidth <= 1920) {
            const optimalZoom = Math.max(0.85, 1 / (dpr * 0.85));
            htmlElement.style.zoom = String(optimalZoom);
        } else {
            htmlElement.style.zoom = '';
        }
    }

    adjustForDPIScaling();
    window.addEventListener('resize', adjustForDPIScaling);
})();
