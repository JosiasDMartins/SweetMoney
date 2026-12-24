// ============================================
// SIMULATIONS.JS - Simulation Mode List Screen
// ============================================
// CSP-compliant: uses data-sim-action (not data-action) to avoid colliding
// with event_delegation.js. No inline handlers, no native alert/confirm.

(function () {
    'use strict';

    var config, i18n, cloneOptions;

    function boot() {
        config = document.getElementById('sim-list-config');
        if (!config) return;
        i18n = readJson('sim-list-i18n', {});
        cloneOptions = readJson('sim-clone-options', { periods: [], family_currencies: [] });
        populatePeriodDropdown();
        bindEvents();
    }

    function readJson(id, fallback) {
        var el = document.getElementById(id);
        if (!el) return fallback;
        try {
            return JSON.parse(el.textContent);
        } catch (e) {
            console.error('[Simulations] Invalid JSON in #' + id, e);
            return fallback;
        }
    }

    function getCsrf() {
        return window.getCookie ? window.getCookie('csrftoken') : '';
    }

    function ajaxPost(url, payload) {
        return fetch(url, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrf(),
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: JSON.stringify(payload)
        }).then(function (resp) {
            return resp.json().then(function (data) {
                return { ok: resp.ok, status: resp.status, data: data };
            });
        });
    }

    function showModal(id) {
        var el = document.getElementById(id);
        if (el) el.classList.remove('hidden');
    }

    function hideModal(id) {
        var el = document.getElementById(id);
        if (el) el.classList.add('hidden');
    }

    function showError(boxId, message) {
        var box = document.getElementById(boxId);
        if (!box) return;
        box.textContent = message;
        box.classList.remove('hidden');
    }

    function clearError(boxId) {
        var box = document.getElementById(boxId);
        if (!box) return;
        box.textContent = '';
        box.classList.add('hidden');
    }

    function populatePeriodDropdown() {
        var select = document.getElementById('sim-create-period');
        if (!select) return;
        select.innerHTML = '';

        var periods = cloneOptions.periods || [];
        var currentVal = '';
        periods.forEach(function (p) {
            var opt = document.createElement('option');
            opt.value = p.value;
            opt.textContent = p.label;
            if (p.is_current) {
                opt.selected = true;
                currentVal = p.value;
            }
            select.appendChild(opt);
        });

        var blankOpt = document.createElement('option');
        blankOpt.value = '__blank__';
        blankOpt.textContent = i18n.startBlank || 'Start from scratch (blank)';
        select.appendChild(blankOpt);

        if (!currentVal && periods.length > 0) {
            select.value = periods[0].value;
        } else if (periods.length === 0) {
            select.value = '__blank__';
        }
        syncCurrencyDropdown();
    }

    function syncCurrencyDropdown() {
        var periodSelect = document.getElementById('sim-create-period');
        var wrapper = document.getElementById('sim-currency-wrapper');
        var currencySelect = document.getElementById('sim-create-currency');
        if (!periodSelect || !wrapper || !currencySelect) return;

        var selectedValue = periodSelect.value;
        var currencies = [];

        if (selectedValue === '__blank__') {
            currencies = cloneOptions.family_currencies || [];
        } else {
            var matched = (cloneOptions.periods || []).find(function (p) {
                return p.value === selectedValue;
            });
            currencies = (matched && matched.currencies) ? matched.currencies : (cloneOptions.family_currencies || []);
        }

        currencySelect.innerHTML = '';
        currencies.forEach(function (c) {
            var opt = document.createElement('option');
            opt.value = c.code;
            opt.textContent = c.symbol ? c.code + ' (' + c.symbol + ')' : c.code;
            currencySelect.appendChild(opt);
        });

        if (currencies.length > 1) {
            var activeCurr = config.dataset.activeCurrency || '';
            var hasActive = currencies.some(function (c) { return c.code === activeCurr; });
            if (hasActive) currencySelect.value = activeCurr;
            wrapper.classList.remove('hidden');
        } else {
            wrapper.classList.add('hidden');
        }
    }

    function openCreateModal() {
        clearError('sim-create-error');
        var nameInput = document.getElementById('sim-create-name');
        if (nameInput) nameInput.value = '';
        syncCurrencyDropdown();
        showModal('sim-create-modal');
        if (nameInput) nameInput.focus();
    }

    function submitCreate() {
        clearError('sim-create-error');
        var nameInput = document.getElementById('sim-create-name');
        var periodSelect = document.getElementById('sim-create-period');
        var currencySelect = document.getElementById('sim-create-currency');
        var submitBtn = document.getElementById('sim-create-submit');

        var name = (nameInput ? nameInput.value : '').trim();
        if (!name) {
            showError('sim-create-error', i18n.nameRequired || 'Simulation name is required.');
            return;
        }

        var payload = {
            name: name,
            source_period: periodSelect ? periodSelect.value : '__blank__',
            currency: currencySelect ? currencySelect.value : ''
        };

        if (submitBtn) {
            submitBtn.disabled = true;
            submitBtn.textContent = i18n.creating || 'Creating...';
        }

        ajaxPost(config.dataset.urlCreate, payload).then(function (res) {
            if (!res.ok) {
                showError('sim-create-error', (res.data && res.data.error) || i18n.networkError || 'Error');
                return;
            }
            if (res.data && res.data.simulation && res.data.simulation.url) {
                window.location.href = res.data.simulation.url;
            } else {
                window.location.reload();
            }
        }).catch(function () {
            showError('sim-create-error', i18n.networkError || 'Error');
        }).finally(function () {
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.textContent = i18n.createSimulation || 'Create Simulation';
            }
        });
    }

    function openRenameModal(simId, simName) {
        clearError('sim-rename-error');
        var idInput = document.getElementById('sim-rename-id');
        var nameInput = document.getElementById('sim-rename-name');
        if (idInput) idInput.value = simId;
        if (nameInput) nameInput.value = simName || '';
        showModal('sim-rename-modal');
        if (nameInput) nameInput.focus();
    }

    function submitRename() {
        clearError('sim-rename-error');
        var simId = (document.getElementById('sim-rename-id') || {}).value;
        var name = ((document.getElementById('sim-rename-name') || {}).value || '').trim();
        if (!name) {
            showError('sim-rename-error', i18n.nameRequired || 'Simulation name is required.');
            return;
        }
        ajaxPost('/api/simulations/' + encodeURIComponent(simId) + '/rename/', { name: name })
            .then(function (res) {
                if (!res.ok) {
                    showError('sim-rename-error', (res.data && res.data.error) || i18n.networkError || 'Error');
                    return;
                }
                var card = document.getElementById('sim-card-' + simId);
                if (card) {
                    var titleEl = card.querySelector('.sim-card-name');
                    if (titleEl) titleEl.textContent = res.data.name;
                    card.querySelectorAll('[data-sim-name]').forEach(function (btn) {
                        btn.setAttribute('data-sim-name', res.data.name);
                    });
                }
                hideModal('sim-rename-modal');
            }).catch(function () {
                showError('sim-rename-error', i18n.networkError || 'Error');
            });
    }

    function openDeleteModal(simId, simName) {
        clearError('sim-delete-error');
        var idInput = document.getElementById('sim-delete-id');
        var nameEl = document.getElementById('sim-delete-name');
        if (idInput) idInput.value = simId;
        if (nameEl) nameEl.textContent = simName || '';
        showModal('sim-delete-modal');
    }

    function submitDelete() {
        clearError('sim-delete-error');
        var simId = (document.getElementById('sim-delete-id') || {}).value;
        ajaxPost('/api/simulations/' + encodeURIComponent(simId) + '/delete/', {})
            .then(function (res) {
                if (!res.ok) {
                    showError('sim-delete-error', (res.data && res.data.error) || i18n.networkError || 'Error');
                    return;
                }
                var card = document.getElementById('sim-card-' + simId);
                if (card) card.remove();
                var grid = document.getElementById('sim-cards-grid');
                if (grid && !grid.querySelector('[data-sim-id]') && !document.getElementById('sim-empty-state')) {
                    var empty = document.createElement('p');
                    empty.id = 'sim-empty-state';
                    empty.className = 'col-span-full text-center text-gray-500 dark:text-gray-400 py-8';
                    empty.textContent = i18n.emptyState || 'No simulations yet.';
                    grid.insertBefore(empty, grid.firstChild);
                }
                hideModal('sim-delete-modal');
            }).catch(function () {
                showError('sim-delete-error', i18n.networkError || 'Error');
            });
    }

    function _onDoc(type, fn, opts) {
        if (window.SMPage && window.SMPage.activePage === 'simulations') {
            window.SMPage.on(document, type, fn, opts);
        } else {
            document.addEventListener(type, fn, opts);
        }
    }

    function bindEvents() {
        var periodSelect = document.getElementById('sim-create-period');
        if (periodSelect) {
            periodSelect.addEventListener('change', syncCurrencyDropdown);
        }

        _onDoc('click', function (event) {
            var target = event.target.closest('[data-sim-action]');
            if (!target) return;
            var action = target.getAttribute('data-sim-action');
            if (action === 'open-create-modal') {
                openCreateModal();
            } else if (action === 'submit-create') {
                submitCreate();
            } else if (action === 'open-rename-modal') {
                openRenameModal(target.getAttribute('data-sim-id'), target.getAttribute('data-sim-name'));
            } else if (action === 'submit-rename') {
                submitRename();
            } else if (action === 'open-delete-modal') {
                openDeleteModal(target.getAttribute('data-sim-id'), target.getAttribute('data-sim-name'));
            } else if (action === 'submit-delete') {
                submitDelete();
            } else if (action === 'close-modal') {
                hideModal(target.getAttribute('data-modal-id'));
            }
        });

        _onDoc('keydown', function (event) {
            if (event.key === 'Escape') {
                ['sim-create-modal', 'sim-rename-modal', 'sim-delete-modal'].forEach(hideModal);
            }
        });
    }

    if (window.SMPage) {
        window.SMPage.register('simulations', boot);
    }

    function _bootSimulations() {
        if (window.SMPage && !window.SMPage.isRegistered('simulations')) {
            window.SMPage.register('simulations', boot);
        }
        if (document.getElementById('sim-list-config')) {
            if (window.SMPage) {
                window.SMPage.mount('simulations');
            } else {
                boot();
            }
        }
    }

    if (document.readyState !== 'complete') {
        document.addEventListener('DOMContentLoaded', _bootSimulations);
    }
})();
