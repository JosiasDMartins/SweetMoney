// ============================================
// SIMULATION_DASHBOARD.JS - Isolated Sandbox Dashboard
// ============================================
// CSP-compliant: uses data-sim-action (not data-action).
// Never loads dashboard.js, dashboard_realtime.js, or credit_cards.js.

(function () {
    'use strict';

    var config, i18n, pieChart, readonlyInvestments = [];

    function _onDoc(type, fn, opts) {
        if (window.SMPage && window.SMPage.activePage === 'simulation_dashboard') {
            window.SMPage.on(document, type, fn, opts);
        } else {
            document.addEventListener(type, fn, opts);
        }
    }

    function boot() {
        config = document.getElementById('sim-dashboard-config');
        if (!config) return;
        i18n = readJson('sim-dashboard-i18n', {});
        if (window.SMPage) {
            window.SMPage.onCleanup(function () {
                if (pieChart && typeof pieChart.destroy === 'function') {
                    pieChart.destroy();
                    pieChart = null;
                }
            });
        }
        var topExpenses = readJson('sim-top-expenses', []);
        renderPieChart(topExpenses);
        bindEvents();
        initGroupDragAndDrop();
        initIncomeDragAndDrop();
        mountMoneyInputs();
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

    function ajaxGet(url) {
        return fetch(url, {
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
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

    function confirmDialog(message) {
        if (window.GenericModal && typeof window.GenericModal.confirm === 'function') {
            return window.GenericModal.confirm(message);
        }
        return Promise.resolve(false);
    }

    function alertDialog(message) {
        if (window.GenericModal && typeof window.GenericModal.alert === 'function') {
            return window.GenericModal.alert(message);
        }
        return Promise.resolve();
    }

    // ============================================================
    // Pie Chart & Summary Refresh
    // ============================================================

    var PIE_COLORS = ['#6366f1', '#ef4444', '#f59e0b', '#10b981', '#8b5cf6', '#64748b'];

    function renderPieChart(topExpenses) {
        var canvas = document.getElementById('simExpensesPieChart');
        var emptyEl = document.getElementById('sim-pie-empty');
        if (!canvas || typeof Chart === 'undefined') return;

        var items = Array.isArray(topExpenses) ? topExpenses : [];
        if (items.length === 0) {
            if (pieChart) {
                pieChart.destroy();
                pieChart = null;
            }
            if (emptyEl) emptyEl.classList.remove('hidden');
            canvas.style.visibility = 'hidden';
            return;
        }

        if (emptyEl) emptyEl.classList.add('hidden');
        canvas.style.visibility = 'visible';

        var labels = items.map(function (it) { return it.name; });
        var values = items.map(function (it) { return it.amount; });

        if (pieChart) {
            pieChart.data.labels = labels;
            pieChart.data.datasets[0].data = values;
            pieChart.update();
            return;
        }

        pieChart = new Chart(canvas.getContext('2d'), {
            type: 'doughnut',
            data: {
                labels: labels,
                datasets: [{
                    data: values,
                    backgroundColor: PIE_COLORS.slice(0, Math.max(labels.length, 1)),
                    borderWidth: 2
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: {
                    duration: 220
                },
                plugins: {
                    legend: {
                        position: 'right',
                        labels: { boxWidth: 12, font: { size: 11 } }
                    },
                    tooltip: {
                        callbacks: {
                            label: function (ctx) {
                                return ctx.label + ': ' + sym() + ' ' + formatMoney(ctx.raw);
                            }
                        }
                    }
                }
            }
        });
    }

    function applySummaryPayload(data) {
        if (!data) return;
        var s = data.summary;
        if (s) {
            setText('sim-balance-est-income', sym() + ' ' + formatMoney(s.total_budgeted_income));
            setText('sim-balance-real-income', sym() + ' ' + formatMoney(s.total_realized_income));
            setText('sim-balance-est-expense', sym() + ' ' + formatMoney(s.total_budgeted_expense));
            setText('sim-balance-real-expense', sym() + ' ' + formatMoney(s.total_realized_expense));
            setResultCell('sim-balance-est-result', s.estimated_result);
            setResultCell('sim-balance-real-result', s.realized_result);

            setText('sim-metric-income', sym() + ' ' + formatMoney(s.total_realized_income));
            setResultCell('sim-metric-savings', s.realized_result);
            setText('sim-metric-investments', sym() + ' ' + formatMoney(s.total_realized_investment));
            setText('sim-metric-commitment', s.income_commitment + '%');
            var highestText = s.highest_expense_name
                ? s.highest_expense_name + ' (' + sym() + ' ' + formatMoney(s.highest_expense_amount) + ')'
                : sym() + ' ' + formatMoney(0);
            setText('sim-metric-highest', highestText);
        }

        if (Array.isArray(data.top_expenses)) {
            renderPieChart(data.top_expenses);
        }

        if (Array.isArray(data.credit_cards)) {
            data.credit_cards.forEach(function (card) {
                var row = document.getElementById('sim-card-row-' + card.id);
                if (!row) return;
                var paidEl = row.querySelector('.sim-card-paid-amount');
                var billEl = row.querySelector('.sim-card-bill-amount');
                var payBtn = row.querySelector('.sim-card-pay-btn');
                if (paidEl) paidEl.textContent = sym() + ' ' + formatMoney(card.paid_total);
                if (billEl) billEl.textContent = sym() + ' ' + formatMoney(card.bill_total);
                if (payBtn) {
                    var label = payBtn.querySelector('span:last-child');
                    if (card.bill_paid) {
                        payBtn.className = 'sim-card-pay-btn inline-flex items-center gap-1 px-2 py-1 rounded text-xs font-medium transition-colors bg-green-600 text-white border border-green-600 hover:bg-green-700';
                        if (label) label.textContent = i18n.paid || 'Paid';
                    } else {
                        payBtn.className = 'sim-card-pay-btn inline-flex items-center gap-1 px-2 py-1 rounded text-xs font-medium transition-colors bg-transparent text-green-600 dark:text-green-400 border border-green-600/60 hover:bg-green-50 dark:hover:bg-green-900/20';
                        if (label) label.textContent = i18n.pay || 'Pay';
                    }
                }
            });
        }
    }

    function setText(id, text) {
        var el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    function setResultCell(id, rawVal) {
        var el = document.getElementById(id);
        if (!el) return;
        var num = parseFloat(rawVal);
        if (isNaN(num)) num = 0;
        el.textContent = sym() + ' ' + formatMoney(num);
        el.classList.remove('text-green-600', 'dark:text-green-400', 'text-red-600', 'dark:text-red-400');
        if (num >= 0) {
            el.classList.add('text-green-600', 'dark:text-green-400');
        } else {
            el.classList.add('text-red-600', 'dark:text-red-400');
        }
    }

    // ============================================================
    // Income CRUD
    // ============================================================

    function buildIncomeRow(tx) {
        var tr = document.createElement('tr');
        tr.id = 'sim-income-row-' + tx.id;
        tr.setAttribute('data-tx-id', tx.id);
        tr.setAttribute('data-mode', 'display');
        tr.setAttribute('data-realized', tx.realized ? 'true' : 'false');
        tr.setAttribute('data-date', tx.date);
        tr.setAttribute('data-amount', tx.amount);
        tr.setAttribute('data-description', tx.description);
        tr.setAttribute('draggable', 'true');
        tr.className = 'sim-draggable-income-row hover:bg-slate-50 dark:hover:bg-gray-700/50';

        var badgeHtml = tx.is_investment_withdrawal
            ? '<span class="block mt-0.5 inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold bg-orange-100 text-orange-700 dark:bg-orange-900/40 dark:text-orange-300">' + esc(i18n.simulatedWithdrawal || 'Simulated Withdrawal') + '</span>'
            : '';

        var amountColor = tx.realized ? 'text-green-600 dark:text-green-400' : 'text-gray-400 dark:text-gray-500';
        var toggleBg = tx.realized ? 'bg-green-500' : 'bg-gray-300 dark:bg-gray-600';
        var knobPos = tx.realized ? 'translate-x-4' : '';

        tr.innerHTML = ''
            + '<td class="px-2 py-3 text-center sim-drag-handle-income">'
            + '<span class="material-symbols-outlined text-gray-400 dark:text-gray-500 text-base cursor-grab active:cursor-grabbing">drag_indicator</span></td>'
            + '<td class="py-3 px-3 text-sm text-[#0d171b] dark:text-white">'
            + '<div class="sim-cell-desc-display truncate" title="' + esc(tx.description) + '"><span>' + esc(tx.description) + '</span>' + badgeHtml + '</div>'
            + '<div class="sim-cell-desc-edit hidden"><input type="text" size="1" data-sim-field="description" value="' + esc(tx.description) + '" class="inline-edit-input inline-edit-input-xs"></div></td>'
            + '<td class="py-3 px-2 text-xs text-gray-500 dark:text-gray-400 text-center">'
            + '<div class="sim-cell-date-display whitespace-nowrap">' + esc(tx.date_short) + '</div>'
            + '<div class="sim-cell-date-edit hidden compact-date-wrap"><input type="date" data-sim-field="date" value="' + esc(tx.date) + '" data-display-value="' + esc(tx.date_short) + '" class="compact-date-input"></div></td>'
            + '<td class="py-3 px-3 text-sm text-right ' + amountColor + ' sim-amount-cell">'
            + '<div class="sim-cell-amount-display whitespace-nowrap">' + esc(sym()) + ' ' + esc(formatMoney(tx.amount)) + '</div>'
            + '<div class="sim-cell-amount-edit hidden"><input type="text" inputmode="decimal" size="1" data-sim-field="amount" value="' + esc(formatMoney(tx.amount)) + '" class="inline-edit-input inline-edit-input-xs text-right"></div></td>'
            + '<td class="py-3 px-2 text-center">'
            + '<button type="button" data-sim-action="toggle-income-realized" data-tx-id="' + tx.id + '" class="sim-realized-toggle relative inline-block w-9 h-5 transition duration-200 rounded-full cursor-pointer ' + toggleBg + '">'
            + '<span class="absolute left-0.5 top-0.5 inline-block w-4 h-4 transition-transform duration-200 transform bg-white rounded-full ' + knobPos + '"></span></button></td>'
            + '<td class="px-2 py-3 text-center whitespace-nowrap">'
            + '<div class="sim-actions-display flex justify-center gap-1">'
            + '<button type="button" data-sim-action="edit-income" data-tx-id="' + tx.id + '" class="p-1 text-slate-500 hover:text-blue-600"><span class="material-symbols-outlined text-base">edit</span></button>'
            + '<button type="button" data-sim-action="delete-income" data-tx-id="' + tx.id + '" class="p-1 text-slate-500 hover:text-red-500"><span class="material-symbols-outlined text-base">delete</span></button></div>'
            + '<div class="sim-actions-edit hidden flex justify-center gap-1">'
            + '<button type="button" data-sim-action="save-income" data-tx-id="' + tx.id + '" class="p-1 text-green-600 hover:text-green-700"><span class="material-symbols-outlined text-base">check</span></button>'
            + '<button type="button" data-sim-action="cancel-income" data-tx-id="' + tx.id + '" class="p-1 text-slate-500 hover:text-red-500"><span class="material-symbols-outlined text-base">close</span></button></div></td>';
        return tr;
    }

    function openNewIncomeRow() {
        var row = document.getElementById('sim-new-income-row');
        if (!row) return;
        row.classList.remove('hidden');
        var desc = row.querySelector('[data-sim-field="description"]');
        if (desc) desc.focus();
        mountMoneyInputs();
    }

    function cancelNewIncomeRow() {
        var row = document.getElementById('sim-new-income-row');
        if (!row) return;
        row.classList.add('hidden');
        var desc = row.querySelector('[data-sim-field="description"]');
        var date = row.querySelector('[data-sim-field="date"]');
        var amt = row.querySelector('[data-sim-field="amount"]');
        if (desc) desc.value = '';
        if (date) date.value = config.dataset.todayDate || '';
        if (amt) amt.value = '0' + decSep() + '00';
        var toggle = row.querySelector('.sim-new-realized-toggle');
        if (toggle) {
            toggle.setAttribute('data-realized', 'false');
            toggle.className = 'sim-new-realized-toggle relative inline-block w-9 h-5 transition duration-200 rounded-full cursor-pointer bg-gray-300 dark:bg-gray-600';
            toggle.querySelector('span').classList.remove('translate-x-4');
        }
    }

    function saveNewIncome() {
        var row = document.getElementById('sim-new-income-row');
        if (!row) return;
        var desc = (row.querySelector('[data-sim-field="description"]').value || '').trim();
        var date = row.querySelector('[data-sim-field="date"]').value;
        var amt = parseAmount(row.querySelector('[data-sim-field="amount"]'));
        var toggle = row.querySelector('.sim-new-realized-toggle');
        var realized = toggle && toggle.getAttribute('data-realized') === 'true';

        if (!desc || !date || isNaN(amt)) {
            alertDialog(i18n.requiredFields || 'Description, Amount, and Date are required.');
            return;
        }

        ajaxPost(config.dataset.urlSaveItem, {
            flow_group_id: config.dataset.incomeGroupId,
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
            var empty = document.getElementById('sim-income-empty-row');
            if (empty) empty.remove();
            var tbody = document.getElementById('sim-income-items-body');
            tbody.insertBefore(buildIncomeRow(res.data.transaction), row);
            cancelNewIncomeRow();
            applySummaryPayload(res.data);
            mountMoneyInputs();
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    function setIncomeEditMode(txId, editing) {
        var row = document.getElementById('sim-income-row-' + txId);
        if (!row) return;
        row.setAttribute('data-mode', editing ? 'edit' : 'display');
        row.querySelector('.sim-cell-desc-display').classList.toggle('hidden', editing);
        row.querySelector('.sim-cell-desc-edit').classList.toggle('hidden', !editing);
        row.querySelector('.sim-cell-date-display').classList.toggle('hidden', editing);
        row.querySelector('.sim-cell-date-edit').classList.toggle('hidden', !editing);
        row.querySelector('.sim-cell-amount-display').classList.toggle('hidden', editing);
        row.querySelector('.sim-cell-amount-edit').classList.toggle('hidden', !editing);
        row.querySelector('.sim-actions-display').classList.toggle('hidden', editing);
        row.querySelector('.sim-actions-edit').classList.toggle('hidden', !editing);
        if (editing) {
            mountMoneyInputs();
            var desc = row.querySelector('[data-sim-field="description"]');
            if (desc) desc.focus();
        }
    }

    function saveIncomeEdit(txId) {
        var row = document.getElementById('sim-income-row-' + txId);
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
            flow_group_id: config.dataset.incomeGroupId,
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
            var newRow = buildIncomeRow(res.data.transaction);
            row.replaceWith(newRow);
            applySummaryPayload(res.data);
            mountMoneyInputs();
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    function toggleIncomeRealized(txId) {
        var row = document.getElementById('sim-income-row-' + txId);
        if (!row) return;
        var newRealized = row.getAttribute('data-realized') !== 'true';
        ajaxPost(config.dataset.urlSaveItem, {
            flow_group_id: config.dataset.incomeGroupId,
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
            row.replaceWith(buildIncomeRow(res.data.transaction));
            applySummaryPayload(res.data);
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    function deleteIncome(txId) {
        confirmDialog(i18n.deleteIncomeConfirm || 'Delete this simulated income entry?').then(function (ok) {
            if (!ok) return;
            ajaxPost(config.dataset.urlDeleteItem, { transaction_id: txId }).then(function (res) {
                if (!res.ok) {
                    alertDialog((res.data && res.data.error) || i18n.networkError);
                    return;
                }
                var row = document.getElementById('sim-income-row-' + txId);
                if (row) row.remove();
                var tbody = document.getElementById('sim-income-items-body');
                if (tbody && !tbody.querySelector('.sim-draggable-income-row') && !document.getElementById('sim-income-empty-row')) {
                    var empty = document.createElement('tr');
                    empty.id = 'sim-income-empty-row';
                    empty.innerHTML = '<td colspan="6" class="py-4 px-4 text-center text-sm text-gray-500 dark:text-gray-400">' + esc(i18n.noIncome || 'No income transactions recorded yet.') + '</td>';
                    tbody.insertBefore(empty, document.getElementById('sim-new-income-row'));
                }
                applySummaryPayload(res.data);
            }).catch(function () {
                alertDialog(i18n.networkError);
            });
        });
    }

    // ============================================================
    // Simulated Credit Cards
    // ============================================================

    function openCardModal(cardId, cardName, dueDay) {
        clearError('sim-card-error');
        var title = document.getElementById('sim-card-modal-title');
        document.getElementById('sim-card-edit-id').value = cardId || '';
        document.getElementById('sim-card-name-input').value = cardName || '';
        document.getElementById('sim-card-due-day-input').value = dueDay || '';
        if (title) title.textContent = cardId ? (i18n.editCard || 'Edit Card') : (i18n.addCard || 'Add Credit Card');
        showModal('sim-card-modal');
    }

    function submitCard() {
        clearError('sim-card-error');
        var cardId = (document.getElementById('sim-card-edit-id').value || '').trim();
        var name = (document.getElementById('sim-card-name-input').value || '').trim();
        var dueDay = (document.getElementById('sim-card-due-day-input').value || '').trim();
        if (!name) {
            showError('sim-card-error', i18n.nameRequired || 'Name is required.');
            return;
        }
        var url = cardId
            ? config.dataset.urlCardUpdateBase + encodeURIComponent(cardId) + '/update/'
            : config.dataset.urlCardCreate;
        ajaxPost(url, { name: name, due_day: dueDay || null }).then(function (res) {
            if (!res.ok) {
                showError('sim-card-error', (res.data && res.data.error) || i18n.networkError);
                return;
            }
            window.location.reload();
        }).catch(function () {
            showError('sim-card-error', i18n.networkError);
        });
    }

    function toggleCardPaid(cardId) {
        var url = config.dataset.urlCardUpdateBase + encodeURIComponent(cardId) + '/toggle-paid/';
        ajaxPost(url, {}).then(function (res) {
            if (!res.ok) {
                alertDialog((res.data && res.data.error) || i18n.networkError);
                return;
            }
            applySummaryPayload(res.data);
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    function openDeleteCardModal(cardId, cardName) {
        document.getElementById('sim-delete-card-id').value = cardId;
        document.getElementById('sim-delete-card-name').textContent = cardName || '';
        showModal('sim-delete-card-modal');
    }

    function submitDeleteCard() {
        var cardId = document.getElementById('sim-delete-card-id').value;
        var url = config.dataset.urlGroupDeleteBase + encodeURIComponent(cardId) + '/delete/';
        ajaxPost(url, {}).then(function (res) {
            if (!res.ok) {
                alertDialog((res.data && res.data.error) || i18n.networkError);
                return;
            }
            window.location.reload();
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    // ============================================================
    // Read-only Investment Withdrawal Modal
    // ============================================================

    function openWithdrawModal() {
        clearError('sim-withdraw-error');
        document.getElementById('sim-withdraw-loading').classList.remove('hidden');
        document.getElementById('sim-withdraw-empty').classList.add('hidden');
        document.getElementById('sim-withdraw-form').classList.add('hidden');
        document.getElementById('sim-withdraw-submit').disabled = true;
        document.getElementById('sim-withdraw-amount').value = '';
        showModal('sim-withdraw-modal');

        ajaxGet(config.dataset.urlInvestmentsReadonly).then(function (res) {
            document.getElementById('sim-withdraw-loading').classList.add('hidden');
            if (!res.ok) {
                showError('sim-withdraw-error', (res.data && res.data.error) || i18n.networkError);
                return;
            }
            readonlyInvestments = res.data.investments || [];
            if (readonlyInvestments.length === 0) {
                document.getElementById('sim-withdraw-empty').classList.remove('hidden');
                return;
            }
            var select = document.getElementById('sim-withdraw-select');
            select.innerHTML = '';
            readonlyInvestments.forEach(function (inv) {
                var opt = document.createElement('option');
                opt.value = inv.id;
                opt.textContent = inv.name + ' (' + inv.plugin_label + ') — ' + sym() + ' ' + formatMoney(inv.simulated_remaining);
                select.appendChild(opt);
            });
            document.getElementById('sim-withdraw-form').classList.remove('hidden');
            document.getElementById('sim-withdraw-submit').disabled = false;
            updateWithdrawInfo();
            mountMoneyInputs();
        }).catch(function () {
            document.getElementById('sim-withdraw-loading').classList.add('hidden');
            showError('sim-withdraw-error', i18n.networkError);
        });
    }

    function updateWithdrawInfo() {
        var select = document.getElementById('sim-withdraw-select');
        var info = document.getElementById('sim-withdraw-info');
        if (!select || !info) return;
        var inv = readonlyInvestments.find(function (item) {
            return String(item.id) === String(select.value);
        });
        if (!inv) {
            info.innerHTML = '';
            return;
        }
        info.innerHTML = ''
            + '<div class="flex justify-between"><span>' + esc(i18n.realBalance || 'Real balance (read-only)') + ':</span><span class="font-semibold">' + esc(sym()) + ' ' + esc(formatMoney(inv.real_balance)) + '</span></div>'
            + '<div class="flex justify-between"><span>' + esc(i18n.alreadyWithdrawn || 'Already simulated in this scenario') + ':</span><span class="font-semibold text-orange-600 dark:text-orange-400">' + esc(sym()) + ' ' + esc(formatMoney(inv.already_withdrawn)) + '</span></div>'
            + '<div class="flex justify-between border-t border-gray-200 dark:border-gray-700 pt-1"><span>' + esc(i18n.remainingBalance || 'Available to simulate') + ':</span><span class="font-bold text-green-600 dark:text-green-400">' + esc(sym()) + ' ' + esc(formatMoney(inv.simulated_remaining)) + '</span></div>';
    }

    function submitWithdraw() {
        clearError('sim-withdraw-error');
        var invId = document.getElementById('sim-withdraw-select').value;
        var amount = parseAmount(document.getElementById('sim-withdraw-amount'));
        if (isNaN(amount) || amount <= 0) {
            showError('sim-withdraw-error', i18n.amountRequired || 'Enter a valid amount greater than zero.');
            return;
        }
        ajaxPost(config.dataset.urlInvestmentsWithdraw, {
            investment_id: invId,
            amount: amount.toFixed(2)
        }).then(function (res) {
            if (!res.ok) {
                showError('sim-withdraw-error', (res.data && res.data.error) || i18n.networkError);
                return;
            }
            var empty = document.getElementById('sim-income-empty-row');
            if (empty) empty.remove();
            var tbody = document.getElementById('sim-income-items-body');
            tbody.insertBefore(buildIncomeRow(res.data.transaction), document.getElementById('sim-new-income-row'));
            applySummaryPayload(res.data);
            mountMoneyInputs();
            hideModal('sim-withdraw-modal');
        }).catch(function () {
            showError('sim-withdraw-error', i18n.networkError);
        });
    }

    // ============================================================
    // Simulation Rename / Delete
    // ============================================================

    function submitRename() {
        clearError('sim-rename-error');
        var name = (document.getElementById('sim-rename-name').value || '').trim();
        if (!name) {
            showError('sim-rename-error', i18n.nameRequired || 'Name is required.');
            return;
        }
        ajaxPost(config.dataset.urlRename, { name: name }).then(function (res) {
            if (!res.ok) {
                showError('sim-rename-error', (res.data && res.data.error) || i18n.networkError);
                return;
            }
            var title = document.getElementById('sim-dashboard-title');
            if (title) title.textContent = res.data.name;
            hideModal('sim-rename-modal');
        }).catch(function () {
            showError('sim-rename-error', i18n.networkError);
        });
    }

    function submitDelete() {
        ajaxPost(config.dataset.urlDelete, {}).then(function (res) {
            if (!res.ok) {
                alertDialog((res.data && res.data.error) || i18n.networkError);
                return;
            }
            window.location.href = config.dataset.urlSimulations;
        }).catch(function () {
            alertDialog(i18n.networkError);
        });
    }

    // ============================================================
    // Drag & Drop Reorder (Groups + Income)
    // ============================================================

    function initGroupDragAndDrop() {
        var tbody = document.getElementById('sim-expense-groups-tbody');
        if (!tbody) return;
        var dragged = null;

        tbody.addEventListener('dragstart', function (e) {
            var row = e.target.closest('.sim-draggable-group-row');
            if (!row) return;
            dragged = row;
            row.classList.add('opacity-50');
        });
        tbody.addEventListener('dragend', function () {
            if (dragged) dragged.classList.remove('opacity-50');
            dragged = null;
            var ids = Array.from(tbody.querySelectorAll('.sim-draggable-group-row')).map(function (r) {
                return r.getAttribute('data-group-id');
            });
            if (ids.length > 0) {
                ajaxPost(config.dataset.urlReorderGroups, { group_ids: ids });
            }
        });
        tbody.addEventListener('dragover', function (e) {
            e.preventDefault();
            var target = e.target.closest('.sim-draggable-group-row');
            if (!dragged || !target || target === dragged) return;
            var rect = target.getBoundingClientRect();
            if (e.clientY < rect.top + rect.height / 2) {
                tbody.insertBefore(dragged, target);
            } else {
                tbody.insertBefore(dragged, target.nextSibling);
            }
        });
        tbody.addEventListener('click', function (e) {
            if (e.target.closest('.sim-drag-handle-group')) return;
            var row = e.target.closest('.sim-draggable-group-row');
            if (row && row.dataset.groupUrl) {
                window.location.href = row.dataset.groupUrl;
            }
        });
    }

    function initIncomeDragAndDrop() {
        var tbody = document.getElementById('sim-income-items-body');
        if (!tbody) return;
        var dragged = null;

        tbody.addEventListener('dragstart', function (e) {
            var row = e.target.closest('.sim-draggable-income-row');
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
            var ids = Array.from(tbody.querySelectorAll('.sim-draggable-income-row')).map(function (r) {
                return r.getAttribute('data-tx-id');
            });
            if (ids.length > 0) {
                ajaxPost(config.dataset.urlReorderItems, { item_ids: ids });
            }
        });
        tbody.addEventListener('dragover', function (e) {
            e.preventDefault();
            var target = e.target.closest('.sim-draggable-income-row');
            if (!dragged || !target || target === dragged) return;
            var rect = target.getBoundingClientRect();
            if (e.clientY < rect.top + rect.height / 2) {
                tbody.insertBefore(dragged, target);
            } else {
                tbody.insertBefore(dragged, target.nextSibling);
            }
        });
    }

    // ============================================================
    // Click Delegation
    // ============================================================

    function bindEvents() {
        var withdrawSelect = document.getElementById('sim-withdraw-select');
        if (withdrawSelect) withdrawSelect.addEventListener('change', updateWithdrawInfo);

        _onDoc('click', function (event) {
            var target = event.target.closest('[data-sim-action]');
            if (!target) return;
            var action = target.getAttribute('data-sim-action');
            var txId = target.getAttribute('data-tx-id');
            var cardId = target.getAttribute('data-card-id');

            if (action === 'close-modal') {
                hideModal(target.getAttribute('data-modal-id'));
            } else if (action === 'add-income-row') {
                openNewIncomeRow();
            } else if (action === 'cancel-new-income') {
                cancelNewIncomeRow();
            } else if (action === 'save-new-income') {
                saveNewIncome();
            } else if (action === 'toggle-new-income-realized') {
                var isOn = target.getAttribute('data-realized') === 'true';
                target.setAttribute('data-realized', isOn ? 'false' : 'true');
                target.className = 'sim-new-realized-toggle relative inline-block w-9 h-5 transition duration-200 rounded-full cursor-pointer ' + (isOn ? 'bg-gray-300 dark:bg-gray-600' : 'bg-green-500');
                target.querySelector('span').classList.toggle('translate-x-4', !isOn);
            } else if (action === 'edit-income') {
                setIncomeEditMode(txId, true);
            } else if (action === 'cancel-income') {
                setIncomeEditMode(txId, false);
            } else if (action === 'save-income') {
                saveIncomeEdit(txId);
            } else if (action === 'toggle-income-realized') {
                toggleIncomeRealized(txId);
            } else if (action === 'delete-income') {
                deleteIncome(txId);
            } else if (action === 'open-card-modal') {
                openCardModal(cardId, target.getAttribute('data-card-name'), target.getAttribute('data-card-due-day'));
            } else if (action === 'submit-card') {
                submitCard();
            } else if (action === 'toggle-card-paid') {
                toggleCardPaid(cardId);
            } else if (action === 'open-delete-card-modal') {
                openDeleteCardModal(cardId, target.getAttribute('data-card-name'));
            } else if (action === 'submit-delete-card') {
                submitDeleteCard();
            } else if (action === 'open-withdraw-modal') {
                openWithdrawModal();
            } else if (action === 'submit-withdraw') {
                submitWithdraw();
            } else if (action === 'open-rename-modal') {
                clearError('sim-rename-error');
                showModal('sim-rename-modal');
            } else if (action === 'submit-rename') {
                submitRename();
            } else if (action === 'open-delete-modal') {
                showModal('sim-delete-modal');
            } else if (action === 'submit-delete') {
                submitDelete();
            }
        });

        function syncCompactDate(input) {
            if (!input || !input.value) return;
            var parts = input.value.split('-');
            if (parts.length === 3) {
                input.setAttribute('data-display-value', parts[2] + '/' + parts[1]);
            }
        }
        document.querySelectorAll('.compact-date-input').forEach(syncCompactDate);
        _onDoc('change', function (event) {
            if (event.target && event.target.classList && event.target.classList.contains('compact-date-input')) {
                syncCompactDate(event.target);
            }
        });

        _onDoc('keydown', function (event) {
            if (event.key === 'Escape') {
                ['sim-card-modal', 'sim-delete-card-modal', 'sim-withdraw-modal', 'sim-rename-modal', 'sim-delete-modal'].forEach(hideModal);
            }
        });
    }

    if (window.SMPage) {
        window.SMPage.register('simulation_dashboard', boot);
    }

    function _bootSimulationDashboard() {
        if (window.SMPage && !window.SMPage.isRegistered('simulation_dashboard')) {
            window.SMPage.register('simulation_dashboard', boot);
        }
        if (document.getElementById('sim-dashboard-config')) {
            if (window.SMPage) {
                window.SMPage.mount('simulation_dashboard');
            } else {
                boot();
            }
        }
    }

    if (document.readyState !== 'complete') {
        document.addEventListener('DOMContentLoaded', _bootSimulationDashboard);
    }
})();
