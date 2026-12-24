/**
 * ShopListDashboard.js - Dashboard page for Shopping Lists.
 * Handles clone, delete, and mobile swipe actions.
 * Version: 20261202-001 - T23: apply shoplist list/item broadcasts in real time
 */
(function() {
    'use strict';

    function _onDoc(type, fn, opts) {
        if (window.SMPage && window.SMPage.activePage === 'shoplist_dashboard') {
            window.SMPage.on(document, type, fn, opts);
        } else {
            document.addEventListener(type, fn, opts);
        }
    }

    function _onWs(type, fn) {
        if (window.SMPage && window.SMPage.activePage === 'shoplist_dashboard') {
            window.SMPage.onWs(type, fn);
        } else if (window.wsManager && window.wsManager.registerHandler) {
            window.wsManager.registerHandler(type, fn);
        }
    }

    function mountShopListDashboard() {
        const config = document.getElementById('shoplists-config');
        if (!config) return;

        const CSRF_TOKEN = config.dataset.csrfToken;
        const URL_SHOP_LISTS = config.dataset.urlShopLists;
        const I18N_CONFIRM_DELETE = config.dataset.i18nConfirmDelete;
        const I18N_CONFIRM_DELETE_TITLE = config.dataset.i18nConfirmDeleteTitle;
        const I18N_CLONE_SUCCESS = config.dataset.i18nCloneSuccess;
        const I18N_ERROR = config.dataset.i18nError;
        const I18N_NETWORK_ERROR = config.dataset.i18nNetworkError;

        // Clone list
        document.querySelectorAll('[data-action="clone-list"]').forEach(function(btn) {
            btn.addEventListener('click', function(e) {
                e.preventDefault();
                e.stopPropagation();
                const listId = this.dataset.listId;
                cloneList(listId);
            });
        });

        // Delete list
        document.querySelectorAll('[data-action="delete-list"]').forEach(function(btn) {
            btn.addEventListener('click', function(e) {
                e.preventDefault();
                e.stopPropagation();
                const listId = this.dataset.listId;
                deleteList(listId);
            });
        });

        function cloneList(listId) {
            fetch('/list/' + listId + '/clone/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': CSRF_TOKEN,
                    'X-Requested-With': 'XMLHttpRequest'
                }
            })
            .then(function(response) { return response.json(); })
            .then(function(data) {
                if (data.status === 'success') {
                    window.location.href = data.redirect_url;
                } else {
                    window.GenericModal.alert(data.error || I18N_ERROR);
                }
            })
            .catch(function() {
                window.GenericModal.alert(I18N_NETWORK_ERROR);
            });
        }

        function deleteList(listId) {
            window.GenericModal.confirm(I18N_CONFIRM_DELETE, I18N_CONFIRM_DELETE_TITLE).then(function(confirmed) {
                if (!confirmed) return;

                fetch('/list/' + listId + '/delete/', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': CSRF_TOKEN,
                        'X-Requested-With': 'XMLHttpRequest'
                    }
                })
                .then(function(response) { return response.json(); })
                .then(function(data) {
                    if (data.status === 'success') {
                        document.querySelectorAll('[data-list-id="' + listId + '"]').forEach(function(el) {
                            el.remove();
                        });
                        if (!document.querySelector('[data-list-id]')) {
                            window.location.reload();
                        }
                    } else {
                        window.GenericModal.alert(data.error || I18N_ERROR);
                    }
                })
                .catch(function() {
                    window.GenericModal.alert(I18N_NETWORK_ERROR);
                });
            });
        }

        // ==============================================
        // REALTIME (v1.8.1 T23): remote list changes
        // ==============================================
        // Other family members' list/item operations arrive over WebSocket
        // and are applied here idempotently, keyed by list id. The actor's
        // own UI already reflects its own AJAX/form result, so own-action
        // broadcasts are skipped.
        if (window.wsManager) {
            const baseConfig = document.getElementById('base-config');
            const I18N_ITEMS = config.dataset.i18nItems || 'items';

            function isOwnRealtimeAction(actor) {
                const currentUserId = baseConfig && baseConfig.dataset.userId;
                const actorId = actor && actor.id;
                return !!(actorId && currentUserId && String(actorId) === String(currentUserId));
            }

            function formatAmount(value) {
                const decSep = (baseConfig && baseConfig.dataset.decimalSeparator) || '.';
                const thouSep = (baseConfig && baseConfig.dataset.thousandSeparator) || ',';
                const amount = parseFloat(value) || 0;
                const sign = amount < 0 ? '-' : '';
                const parts = Math.abs(amount).toFixed(2).split('.');
                let intPart = parts[0];
                const withSeps = [];
                while (intPart.length > 3) {
                    withSeps.unshift(intPart.slice(-3));
                    intPart = intPart.slice(0, -3);
                }
                return sign + [intPart].concat(withSeps).join(thouSep) + decSep + parts[1];
            }

            function updateListCards(data) {
                if (!data || data.id === undefined || data.id === null) return;
                const listId = String(data.id);
                const itemsText = (data.item_count || 0) + ' ' + I18N_ITEMS;
                const totalText = (data.currency_symbol || '') + ' ' +
                    formatAmount(data.total_amount || '0');
                document.querySelectorAll(
                    '[data-list-id="' + listId + '"]').forEach(function (card) {
                    const nameEl = card.querySelector('.shoplist-list-name');
                    if (nameEl) {
                        const symbolSpan = nameEl.querySelector('span');
                        nameEl.textContent = data.name || '';
                        if (symbolSpan) nameEl.appendChild(symbolSpan);
                    }
                    const symbolChip = card.querySelector('.flex-shrink-0');
                    if (symbolChip) symbolChip.textContent = data.currency_symbol || '';
                    card.querySelectorAll('.shoplist-item-count').forEach(function (el) {
                        el.textContent = itemsText;
                    });
                    card.querySelectorAll('.shoplist-list-total').forEach(function (el) {
                        el.textContent = totalText;
                    });
                });
            }

            function updateListAggregates(data) {
                updateListCards({
                    id: data.shop_list_id,
                    item_count: data.list_item_count,
                    total_amount: data.list_total_amount,
                    currency_symbol: data.currency_symbol,
                });
            }

            _onWs('shoplist_created', function (data) {
                if (isOwnRealtimeAction(data.actor)) return;
                const exists = document.querySelector(
                    '[data-list-id="' + String(data.data.id) + '"]');
                if (!exists) {
                    // Card markup is server-rendered; refresh so the new
                    // list shows up without a manual reload.
                    window.location.reload();
                    return;
                }
                updateListCards(data.data);
            });

            _onWs('shoplist_updated', function (data) {
                if (isOwnRealtimeAction(data.actor)) return;
                updateListCards(data.data);
            });

            _onWs('shoplist_deleted', function (data) {
                if (isOwnRealtimeAction(data.actor)) return;
                document.querySelectorAll(
                    '[data-list-id="' + String(data.data.id) + '"]').forEach(function (el) {
                    el.remove();
                });
                if (!document.querySelector('[data-list-id]')) {
                    window.location.reload();
                }
            });

            _onWs('shoplist_item_saved', function (data) {
                if (isOwnRealtimeAction(data.actor)) return;
                updateListAggregates(data.data);
            });

            _onWs('shoplist_item_deleted', function (data) {
                if (isOwnRealtimeAction(data.actor)) return;
                updateListAggregates(data.data);
            });

            console.log('[ShopListDashboard RT] Realtime handlers registered');
        }

        // Mobile swipe for list rows
        initMobileSwipe();
    }

    function initMobileSwipe() {
        const rows = document.querySelectorAll('.swipeable-list-row');
        if (!rows.length) return;

        let currentRevealedRow = null;
        const swipeThreshold = 80;   // min px (leftward) to reveal the action buttons
        const moveThreshold = 10;    // horizontal px before a gesture counts as a swipe
        const scrollThreshold = 15;  // vertical px that means the user is scrolling

        rows.forEach(function(row) {
            const content = row.querySelector('.list-row-content');
            if (!content) return;

            let startX = 0;
            let startY = 0;
            let currentX = 0;
            let currentY = 0;
            let isDragging = false;
            let isScrolling = false;

            content.addEventListener('touchstart', function(e) {
                startX = e.touches[0].clientX;
                startY = e.touches[0].clientY;
                currentX = startX;
                currentY = startY;
                isDragging = false;
                isScrolling = false;
                if (currentRevealedRow && currentRevealedRow !== row) {
                    currentRevealedRow.classList.remove('actions-revealed');
                    currentRevealedRow.style.transform = '';
                    currentRevealedRow = null;
                }
            }, { passive: true });

            content.addEventListener('touchmove', function(e) {
                if (isScrolling) return;
                currentX = e.touches[0].clientX;
                currentY = e.touches[0].clientY;
                const deltaX = currentX - startX;
                const deltaY = currentY - startY;

                // Vertical scroll dominates -> not a swipe (let the page scroll)
                if (!isDragging && Math.abs(deltaY) > scrollThreshold && Math.abs(deltaY) > Math.abs(deltaX)) {
                    isScrolling = true;
                    return;
                }

                // Only a deliberate leftward horizontal gesture starts swiping, so a tap
                // (or natural finger jitter) does not involuntarily shift the row.
                if (deltaX < -moveThreshold && Math.abs(deltaX) > Math.abs(deltaY)) {
                    isDragging = true;
                    const translateX = Math.max(deltaX, -168);
                    row.style.transform = 'translateX(' + translateX + 'px)';
                    row.style.transition = 'none';
                }
            }, { passive: true });

            content.addEventListener('touchend', function() {
                if (isScrolling) {
                    isScrolling = false;
                    return;
                }
                // A tap (no deliberate swipe) leaves the transform untouched so the row's
                // link click navigates normally with no involuntary shift.
                if (!isDragging) return;
                isDragging = false;
                const deltaX = currentX - startX;
                const deltaY = currentY - startY;
                row.style.transition = '';

                if (deltaX < -swipeThreshold && Math.abs(deltaX) > Math.abs(deltaY)) {
                    row.classList.add('actions-revealed');
                    row.style.transform = 'translateX(-168px)';
                    currentRevealedRow = row;
                } else {
                    row.classList.remove('actions-revealed');
                    row.style.transform = '';
                    if (currentRevealedRow === row) currentRevealedRow = null;
                }
                startX = 0;
                currentX = 0;
            }, { passive: true });
        });

        // Tap elsewhere to close
        _onDoc('touchstart', function(e) {
            if (currentRevealedRow && !currentRevealedRow.contains(e.target)) {
                currentRevealedRow.classList.remove('actions-revealed');
                currentRevealedRow.style.transform = '';
                currentRevealedRow = null;
            }
        }, { passive: true });
    }

    if (window.SMPage) {
        window.SMPage.register('shoplist_dashboard', mountShopListDashboard);
    }

    function _bootShopListDashboard() {
        if (window.SMPage && !window.SMPage.isRegistered('shoplist_dashboard')) {
            window.SMPage.register('shoplist_dashboard', mountShopListDashboard);
        }
        if (document.getElementById('shoplists-config')) {
            if (window.SMPage) {
                window.SMPage.mount('shoplist_dashboard');
            } else {
                mountShopListDashboard();
            }
        }
    }

    if (document.readyState !== 'complete') {
        document.addEventListener('DOMContentLoaded', _bootShopListDashboard);
    }
})();
