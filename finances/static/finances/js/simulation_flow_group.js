// ============================================
// SIMULATION_FLOW_GROUP.JS - Simulation Group Editor
// ============================================
// CSP-compliant: uses data-sim-action (not data-action).

(function () {
    'use strict';

    var config, i18n;

    function _onDoc(type, fn, opts) {
        if (window.SMPage && window.SMPage.activePage === 'simulation_flow_group') {
            window.SMPage.on(document, type, fn, opts);
        } else {
            document.addEventListener(type, fn, opts);
        }
    }

    function boot() {
        config = document.getElementById('sim-group-config');
        if (!config) return;
        i18n = readJson('sim-group-i18n', {});
        mountMoneyInputs();
        bindEvents();
        initTxDragAndDrop();
    }

    function readJson(id, fallback) {
        var el = document.getElementById(id);
        if (!el) return fallback;
        try {
            return JSON.parse(el.textContent);
        } catch (e) {
            return fallback;
        }
    }

    function getCsrf() {
        return window.getCookie ? window.getCookie('csrftoken') : '';
    }

    function sym() {
        return config.dataset.currencySymbol || '$';
    }

    function decSep() {
        return config.dataset.decimalSeparator || window.decimalSeparator || '.';
    }

    function thouSep() {
        return config.dataset.thousandSeparator || window.thousandSeparator || ',';
    }

    function formatMoney(value) {
        var num = parseFloat(value);
        if (isNaN(num)) num = 0;
        var isNeg = num < 0;
        var absFixed = Math.abs(num).toFixed(2);
        var parts = absFixed.split('.');
        var intPart = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, thouSep());
        return (isNeg ? '-' : '') + intPart + decSep() + parts[1];
    }

    function parseAmount(input) {
        if (!input || String(input.value).trim() === '') return NaN;
        if (window.parseLocaleNumber) {
            return parseFloat(window.parseLocaleNumber(input.value, thouSep(), decSep()));
        }
        return parseFloat(String(input.value).replace(/[^0-9.,-]/g, '').replace(',', '.'));
    }

    function mountMoneyInputs() {
        var selector = 'input[data-sim-field="amount"]';
        if (window.initializeMoneyInputs) window.initializeMoneyInputs(selector);
        if (window.initializeCursorPositioning) window.initializeCursorPositioning(selector);
        if (window.FinancesCalculator) window.FinancesCalculator.init(selector);
    }

    function esc(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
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

    function alertDialog(message) {
        if (window.GenericModal && typeof window.GenericModal.alert === 'function') {
            return window.GenericModal.alert(message);
        }
        return Promise.resolve();
    }

    function confirmDialog(message) {
        if (window.GenericModal && typeof window.GenericModal.confirm === 'function') {
            return window.GenericModal.confirm(message);
        }
        return Promise.resolve(false);
    }

    function recalcGroupTotals() {
        var est = 0;
        var real = 0;
        document.querySelectorAll('#sim-tx-body .sim-draggable-tx-row').forEach(function (row) {
            var amt = parseFloat(row.getAttribute('data-amount') || '0');
            if (isNaN(amt)) amt = 0;
            est += amt;
            if (row.getAttribute('data-realized') === 'true') real += amt;
        });
        var estEl = document.getElementById('sim-group-total-estimated');
        var realEl = document.getElementById('sim-group-total-realized');
        if (estEl) estEl.textContent = sym() + ' ' + formatMoney(est);
        if (realEl) realEl.textContent = sym() + ' ' + formatMoney(real);

        var budget = parseFloat(config.dataset.budgetedAmount || '0');
        var warn = document.getElementById('sim-budget-warning');
        if (warn) warn.classList.toggle('hidden', est <= budget);
    }

    function buildTxRow(tx) {
        var tr = document.createElement('tr');
        tr.id = 'sim-tx-row-' + tx.id;
        tr.setAttribute('data-tx-id', tx.id);
        tr.setAttribute('data-mode', 'display');
        tr.setAttribute('data-realized', tx.realized ? 'true' : 'false');
        tr.setAttribute('data-date', tx.date);
        tr.setAttribute('data-amount', tx.amount);
        tr.setAttribute('data-description', tx.description);
        tr.setAttribute('draggable', 'true');
        tr.className = 'sim-draggable-tx-row hover:bg-slate-50 dark:hover:bg-gray-700/50';

        var toggleBg = tx.realized ? 'bg-green-500' : 'bg-gray-300 dark:bg-gray-600';
        var knobPos = tx.realized ? 'translate-x-4' : '';
        var amtColor = tx.realized ? 'text-green-600 dark:text-green-400' : 'text-blue-600 dark:text-blue-400';

        tr.innerHTML = ''
            + '<td class="px-2 py-3 text-center sim-drag-handle-tx">'
            + '<span class="material-symbols-outlined text-gray-400 dark:text-gray-500 cursor-grab active:cursor-grabbing">drag_indicator</span></td>'
            + '<td class="px-4 py-3 text-sm text-[#0d171b] dark:text-white">'
            + '<span class="sim-tx-desc-display block truncate" title="' + esc(tx.description) + '">' + esc(tx.description) + '</span>'
            + '<input type="text" size="1" data-sim-field="description" value="' + esc(tx.description) + '" class="sim-tx-desc-edit hidden inline-edit-input"></td>'
            + '<td class="px-4 py-3 text-sm text-gray-500 dark:text-gray-400">'
            + '<span class="sim-tx-date-display block whitespace-nowrap">' + esc(tx.date) + '</span>'
            + '<input type="date" data-sim-field="date" value="' + esc(tx.date) + '" class="sim-tx-date-edit hidden inline-edit-input dark:bg-gray-800 dark:text-white"></td>'
            + '<td class="px-4 py-3 text-center">'
            + '<button type="button" data-sim-action="toggle-tx-realized" data-tx-id="' + tx.id + '" class="sim-tx-realized-toggle relative inline-block w-10 h-6 transition duration-200 rounded-full cursor-pointer ' + toggleBg + '">'
            + '<span class="absolute left-1 top-1 inline-block w-4 h-4 transition-transform duration-200 transform bg-white rounded-full ' + knobPos + '"></span></button></td>'
            + '<td class="px-4 py-3 text-sm text-right font-medium ' + amtColor + '">'
            + '<span class="sim-tx-amount-display block whitespace-nowrap">' + esc(sym()) + ' ' + esc(formatMoney(tx.amount)) + '</span>'
            + '<input type="text" inputmode="decimal" size="1" data-sim-field="amount" value="' + esc(formatMoney(tx.amount)) + '" class="sim-tx-amount-edit hidden inline-edit-input text-right"></td>'
            + '<td class="px-4 py-3 text-center whitespace-nowrap">'
            + '<div class="sim-tx-actions-display flex justify-center gap-1">'
            + '<button type="button" data-sim-action="edit-tx" data-tx-id="' + tx.id + '" class="p-1 text-slate-500 hover:text-blue-600"><span class="material-symbols-outlined text-lg">edit</span></button>'
            + '<button type="button" data-sim-action="delete-tx" data-tx-id="' + tx.id + '" class="p-1 text-slate-500 hover:text-red-500"><span class="material-symbols-outlined text-lg">delete</span></button></div>'
            + '<div class="sim-tx-actions-edit hidden flex justify-center gap-1">'
            + '<button type="button" data-sim-action="save-tx" data-tx-id="' + tx.id + '" class="p-1 text-green-600 hover:text-green-700"><span class="material-symbols-outlined text-lg">check</span></button>'
            + '<button type="button" data-sim-action="cancel-tx" data-tx-id="' + tx.id + '" class="p-1 text-slate-500 hover:text-red-500"><span class="material-symbols-outlined text-lg">close</span></button></div></td>';
        return tr;
    }

    function openNewTxRow() {
        var row = document.getElementById('sim-new-tx-row');
        if (!row) return;
        row.classList.remove('hidden');
        var desc = row.querySelector('[data-sim-field="description"]');
        if (desc) desc.focus();
        mountMoneyInputs();
    }

    function cancelNewTxRow() {
        var row = document.getElementById('sim-new-tx-row');
        if (!row) return;
        row.classList.add('hidden');
        row.querySelector('[data-sim-field="description"]').value = '';
        row.querySelector('[data-sim-field="date"]').value = config.dataset.todayDate || '';
        row.querySelector('[data-sim-field="amount"]').value = '0' + decSep() + '00';
        var toggle = row.querySelector('.sim-new-tx-realized-toggle');
        if (toggle) {
            toggle.setAttribute('data-realized', 'false');
            toggle.className = 'sim-new-tx-realized-toggle relative inline-block w-10 h-6 transition duration-200 rounded-full cursor-pointer bg-gray-300 dark:bg-gray-600';
            toggle.querySelector('span').classList.remove('translate-x-4');
        }
    }

    function saveNewTx() {
        var row = document.getElementById('sim-new-tx-row');
        if (!row) return;
        var desc = (row.querySelector('[data-sim-field="description"]').value || '').trim();
        var date = row.querySelector('[data-sim-field="date"]').value;
        var amt = parseAmount(row.querySelector('[data-sim-field="amount"]'));
        var toggle = row.querySelector('.sim-new-tx-realized-toggle');
        var realized = toggle && toggle.getAttribute('data-realized') === 'true';

        if (!desc || !date || isNaN(amt)) {
            alertDialog(i18n.requiredFields || 'Description, Amount, and Date are required.');
            return;
        }

        ajaxPost(config.dataset.urlSaveItem, {
            flow_group_id: config.dataset.groupId,
            transaction_id: 'NEW',
            description: desc,
            amount: amt.toFixed(2),
            date: date,
            realized: realized
        }).then(function (res) {
            if (!res.ok) {
                alertDialog((res.data && res.data.error) || i18n.networkError);
                return;
            }
            var empty = document.getElementById('sim-tx-empty-row');
            if (empty) empty.remove();
            var tbody = document.getElementById('sim-tx-body');
            tbody.insertBefore(buildTxRow(res.data.transaction), row);
            cancelNewTxRow();
            recalcGroupTotals();
            mountMoneyInputs();
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    function setTxEditMode(txId, editing) {
        var row = document.getElementById('sim-tx-row-' + txId);
        if (!row) return;
        row.setAttribute('data-mode', editing ? 'edit' : 'display');
        row.querySelector('.sim-tx-desc-display').classList.toggle('hidden', editing);
        row.querySelector('.sim-tx-desc-edit').classList.toggle('hidden', !editing);
        row.querySelector('.sim-tx-date-display').classList.toggle('hidden', editing);
        row.querySelector('.sim-tx-date-edit').classList.toggle('hidden', !editing);
        row.querySelector('.sim-tx-amount-display').classList.toggle('hidden', editing);
        row.querySelector('.sim-tx-amount-edit').classList.toggle('hidden', !editing);
        row.querySelector('.sim-tx-actions-display').classList.toggle('hidden', editing);
        row.querySelector('.sim-tx-actions-edit').classList.toggle('hidden', !editing);
        if (editing) {
            mountMoneyInputs();
            row.querySelector('[data-sim-field="description"]').focus();
        }
    }

    function saveTxEdit(txId) {
        var row = document.getElementById('sim-tx-row-' + txId);
        if (!row) return;
        var desc = (row.querySelector('[data-sim-field="description"]').value || '').trim();
        var date = row.querySelector('[data-sim-field="date"]').value;
        var amt = parseAmount(row.querySelector('[data-sim-field="amount"]'));
        var realized = row.getAttribute('data-realized') === 'true';

        if (!desc || !date || isNaN(amt)) {
            alertDialog(i18n.requiredFields || 'Description, Amount, and Date are required.');
            return;
        }

        ajaxPost(config.dataset.urlSaveItem, {
            flow_group_id: config.dataset.groupId,
            transaction_id: txId,
            description: desc,
            amount: amt.toFixed(2),
            date: date,
            realized: realized
        }).then(function (res) {
            if (!res.ok) {
                alertDialog((res.data && res.data.error) || i18n.networkError);
                return;
            }
            row.replaceWith(buildTxRow(res.data.transaction));
            recalcGroupTotals();
            mountMoneyInputs();
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    function toggleTxRealized(txId) {
        var row = document.getElementById('sim-tx-row-' + txId);
        if (!row) return;
        var newRealized = row.getAttribute('data-realized') !== 'true';
        ajaxPost(config.dataset.urlSaveItem, {
            flow_group_id: config.dataset.groupId,
            transaction_id: txId,
            description: row.getAttribute('data-description'),
            amount: row.getAttribute('data-amount'),
            date: row.getAttribute('data-date'),
            realized: newRealized
        }).then(function (res) {
            if (!res.ok) {
                alertDialog((res.data && res.data.error) || i18n.networkError);
                return;
            }
            row.replaceWith(buildTxRow(res.data.transaction));
            recalcGroupTotals();
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    function deleteTx(txId) {
        confirmDialog(i18n.deleteTxConfirm || 'Delete this transaction from the simulation?').then(function (ok) {
            if (!ok) return;
            ajaxPost(config.dataset.urlDeleteItem, { transaction_id: txId }).then(function (res) {
                if (!res.ok) {
                    alertDialog((res.data && res.data.error) || i18n.networkError);
                    return;
                }
                var row = document.getElementById('sim-tx-row-' + txId);
                if (row) row.remove();
                var tbody = document.getElementById('sim-tx-body');
                if (tbody && !tbody.querySelector('.sim-draggable-tx-row') && !document.getElementById('sim-tx-empty-row')) {
                    var empty = document.createElement('tr');
                    empty.id = 'sim-tx-empty-row';
                    empty.innerHTML = '<td colspan="6" class="px-6 py-8 text-center text-gray-500 dark:text-gray-400">' + esc(i18n.noTransactions || 'No transactions found for this group.') + '</td>';
                    tbody.insertBefore(empty, document.getElementById('sim-new-tx-row'));
                }
                recalcGroupTotals();
            }).catch(function () {
                alertDialog(i18n.networkError);
            });
        });
    }

    function initTxDragAndDrop() {
        var tbody = document.getElementById('sim-tx-body');
        if (!tbody) return;
        var dragged = null;

        tbody.addEventListener('dragstart', function (e) {
            var row = e.target.closest('.sim-draggable-tx-row');
            if (!row || row.getAttribute('data-mode') === 'edit') {
                e.preventDefault();
                return;
            }
            dragged = row;
            row.classList.add('opacity-50');
        });
        tbody.addEventListener('dragend', function () {
            if (dragged) dragged.classList.remove('opacity-50');
            dragged = null;
            var ids = Array.from(tbody.querySelectorAll('.sim-draggable-tx-row')).map(function (r) {
                return r.getAttribute('data-tx-id');
            });
            if (ids.length > 0) {
                ajaxPost(config.dataset.urlReorderItems, { item_ids: ids });
            }
        });
        tbody.addEventListener('dragover', function (e) {
            e.preventDefault();
            var target = e.target.closest('.sim-draggable-tx-row');
            if (!dragged || !target || target === dragged) return;
            var rect = target.getBoundingClientRect();
            if (e.clientY < rect.top + rect.height / 2) {
                tbody.insertBefore(dragged, target);
            } else {
                tbody.insertBefore(dragged, target.nextSibling);
            }
        });
    }

    function syncTypeCheckboxes(changed) {
        var kids = document.getElementById('sim-fg-kids');
        var inv = document.getElementById('sim-fg-investment');
        var cc = document.getElementById('sim-fg-credit-card');
        if (changed && changed.checked) {
            [kids, inv, cc].forEach(function (el) {
                if (el && el !== changed) el.checked = false;
            });
        }
        var linkedWrap = document.getElementById('sim-linked-card-wrapper');
        if (linkedWrap && cc) linkedWrap.classList.toggle('hidden', !cc.checked);
        var invHint = document.getElementById('sim-investment-hint');
        if (invHint && inv) invHint.classList.toggle('hidden', !inv.checked);
    }

    function bindEvents() {
        document.querySelectorAll('[data-sim-type-checkbox]').forEach(function (cb) {
            cb.addEventListener('change', function () { syncTypeCheckboxes(cb); });
        });

        _onDoc('click', function (event) {
            var target = event.target.closest('[data-sim-action]');
            if (!target) return;
            var action = target.getAttribute('data-sim-action');
            var txId = target.getAttribute('data-tx-id');

            if (action === 'close-modal') {
                hideModal(target.getAttribute('data-modal-id'));
            } else if (action === 'open-delete-group-modal') {
                showModal('sim-delete-group-modal');
            } else if (action === 'submit-delete-group') {
                ajaxPost(config.dataset.urlDeleteGroup, {}).then(function (res) {
                    if (!res.ok) {
                        alertDialog((res.data && res.data.error) || i18n.networkError);
                        return;
                    }
                    window.location.href = config.dataset.urlDashboard;
                }).catch(function () {
                    alertDialog(i18n.networkError);
                });
            } else if (action === 'toggle-kids-realized' && config.dataset.urlKidsToggle) {
                ajaxPost(config.dataset.urlKidsToggle, {}).then(function (res) {
                    if (!res.ok) return;
                    var on = Boolean(res.data.realized);
                    target.setAttribute('data-realized', on ? 'true' : 'false');
                    target.className = 'relative inline-block w-11 h-6 transition duration-200 rounded-full cursor-pointer ' + (on ? 'bg-green-500' : 'bg-gray-300 dark:bg-gray-600');
                    target.querySelector('span').classList.toggle('translate-x-5', on);
                });
            } else if (action === 'toggle-card-paid' && config.dataset.urlCardTogglePaid) {
                ajaxPost(config.dataset.urlCardTogglePaid, {}).then(function (res) {
                    if (!res.ok) return;
                    var paid = Boolean(res.data.bill_paid);
                    target.setAttribute('data-paid', paid ? 'true' : 'false');
                    var label = document.getElementById('sim-card-pay-label');
                    if (paid) {
                        target.className = 'inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold transition-colors bg-green-600 text-white border border-green-600 hover:bg-green-700';
                        if (label) label.textContent = i18n.paid || 'Paid';
                    } else {
                        target.className = 'inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold transition-colors bg-transparent text-green-600 dark:text-green-400 border border-green-600 hover:bg-green-50 dark:hover:bg-green-900/20';
                        if (label) label.textContent = i18n.pay || 'Pay';
                    }
                });
            } else if (action === 'add-tx-row') {
                openNewTxRow();
            } else if (action === 'cancel-new-tx') {
                cancelNewTxRow();
            } else if (action === 'save-new-tx') {
                saveNewTx();
            } else if (action === 'toggle-new-tx-realized') {
                var isOn = target.getAttribute('data-realized') === 'true';
                target.setAttribute('data-realized', isOn ? 'false' : 'true');
                target.className = 'sim-new-tx-realized-toggle relative inline-block w-10 h-6 transition duration-200 rounded-full cursor-pointer ' + (isOn ? 'bg-gray-300 dark:bg-gray-600' : 'bg-green-500');
                target.querySelector('span').classList.toggle('translate-x-4', !isOn);
            } else if (action === 'edit-tx') {
                setTxEditMode(txId, true);
            } else if (action === 'cancel-tx') {
                setTxEditMode(txId, false);
            } else if (action === 'save-tx') {
                saveTxEdit(txId);
            } else if (action === 'toggle-tx-realized') {
                toggleTxRealized(txId);
            } else if (action === 'delete-tx') {
                deleteTx(txId);
            }
        });
    }

    if (window.SMPage) {
        window.SMPage.register('simulation_flow_group', boot);
    }

    function _bootSimulationFlowGroup() {
        if (window.SMPage && !window.SMPage.isRegistered('simulation_flow_group')) {
            window.SMPage.register('simulation_flow_group', boot);
        }
        if (document.getElementById('sim-group-config')) {
            if (window.SMPage) {
                window.SMPage.mount('simulation_flow_group');
            } else {
                boot();
            }
        }
    }

    if (document.readyState !== 'complete') {
        document.addEventListener('DOMContentLoaded', _bootSimulationFlowGroup);
    }
})();
