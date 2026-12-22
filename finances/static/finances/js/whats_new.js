/**
 * whats_new.js - Mobile-first What's New carousel modal with touch swipe & dismiss (v1.9.0)
 * Strictly CSP-compliant: external file, no inline JS.
 */
(function () {
    'use strict';

    function csrf() {
        return window.getCookie ? window.getCookie('csrftoken') : '';
    }

    function dismissWhatsNew(url) {
        if (!url) return Promise.resolve();
        return fetch(url, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrf(),
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: '{}'
        }).catch(() => {});
    }

    function hideUnreadDots() {
        document.querySelectorAll('.whats-new-unread-dot').forEach(el => el.remove());
    }

    function initPageDismiss() {
        const btn = document.getElementById('whats-new-page-dismiss-btn');
        if (!btn) return;
        btn.addEventListener('click', function () {
            btn.disabled = true;
            dismissWhatsNew(btn.dataset.urlDismiss).then(() => {
                btn.remove();
                hideUnreadDots();
            });
        });
    }

    function initModal() {
        const modal = document.getElementById('whats-new-modal');
        if (!modal) return;

        const dismissUrl = modal.dataset.urlDismiss || '';
        const slides = Array.from(modal.querySelectorAll('[data-wn-slide]'));
        const dots = Array.from(modal.querySelectorAll('[data-wn-dot]'));
        const prevBtn = document.getElementById('wn-prev-btn');
        const nextBtn = document.getElementById('wn-next-btn');
        const doneBtn = document.getElementById('wn-done-btn');
        const closeBtn = document.getElementById('wn-close-btn');
        const counterEl = document.getElementById('wn-step-counter');
        const bodyEl = document.getElementById('wn-modal-body');

        let currentIdx = 0;

        function renderSlide(idx) {
            if (!slides.length) return;
            currentIdx = Math.max(0, Math.min(slides.length - 1, idx));
            slides.forEach((s, i) => s.classList.toggle('hidden', i !== currentIdx));
            dots.forEach((d, i) => {
                d.classList.toggle('bg-primary', i === currentIdx);
                d.classList.toggle('w-6', i === currentIdx);
                d.classList.toggle('bg-gray-300', i !== currentIdx);
                d.classList.toggle('dark:bg-gray-600', i !== currentIdx);
                d.classList.toggle('w-2', i !== currentIdx);
            });
            if (counterEl) {
                counterEl.textContent = (currentIdx + 1) + ' / ' + slides.length;
            }
            if (prevBtn) prevBtn.disabled = currentIdx === 0;
            const isLast = currentIdx === slides.length - 1;
            if (nextBtn) nextBtn.classList.toggle('hidden', isLast);
            if (doneBtn) doneBtn.classList.toggle('hidden', !isLast);
            if (bodyEl) bodyEl.scrollTop = 0;
        }

        function closeAndDismiss() {
            modal.classList.add('hidden');
            dismissWhatsNew(dismissUrl).then(hideUnreadDots);
        }

        if (prevBtn) prevBtn.addEventListener('click', () => renderSlide(currentIdx - 1));
        if (nextBtn) nextBtn.addEventListener('click', () => renderSlide(currentIdx + 1));
        if (doneBtn) doneBtn.addEventListener('click', closeAndDismiss);
        if (closeBtn) closeBtn.addEventListener('click', closeAndDismiss);

        dots.forEach((dot, i) => {
            dot.addEventListener('click', () => renderSlide(i));
        });

        // Mobile horizontal swipe support
        let touchStartX = null;
        let touchStartY = null;
        if (bodyEl) {
            bodyEl.addEventListener('touchstart', function (e) {
                if (e.touches && e.touches.length === 1) {
                    touchStartX = e.touches[0].clientX;
                    touchStartY = e.touches[0].clientY;
                }
            }, { passive: true });
            bodyEl.addEventListener('touchend', function (e) {
                if (touchStartX === null || !e.changedTouches || !e.changedTouches.length) return;
                const dx = e.changedTouches[0].clientX - touchStartX;
                const dy = e.changedTouches[0].clientY - touchStartY;
                touchStartX = null;
                touchStartY = null;
                if (Math.abs(dx) > 40 && Math.abs(dx) > Math.abs(dy) * 1.5) {
                    if (dx < 0 && currentIdx < slides.length - 1) renderSlide(currentIdx + 1);
                    else if (dx > 0 && currentIdx > 0) renderSlide(currentIdx - 1);
                }
            }, { passive: true });
        }

        document.addEventListener('keydown', function (e) {
            if (modal.classList.contains('hidden')) return;
            if (e.key === 'Escape') closeAndDismiss();
            else if (e.key === 'ArrowRight' && currentIdx < slides.length - 1) renderSlide(currentIdx + 1);
            else if (e.key === 'ArrowLeft' && currentIdx > 0) renderSlide(currentIdx - 1);
        });

        renderSlide(0);
    }

    document.addEventListener('DOMContentLoaded', function () {
        initPageDismiss();
        initModal();
    });
})();
