// Version: 20261211-001 - Sync dashboard balance sheet on card and card-item updates;
// cycle-isolated credit cards, Paid toggle, clickable paid-bill navigation, no budget on cycle cards.
/**
 * Credit Cards dashboard box & card detail Paid toggle (v1.8.2).
 * Handles: card list rendering, Add/Edit card modal, Paid toggle modal
 * (single/multiple open bills, reversal, direct clickable paid-bill links),
 * card deletion, drag-and-drop ordering and real-time WebSocket sync.
 */
(function () {
    'use strict';

    function getConfig() {
        // flowgroup-config wins over base-config: the card page needs the
        // credit-card URLs and the card's own currency/period context.
        const el = document.getElementById('dashboard-config') ||
            document.getElementById('flowgroup-config') ||
            document.getElementById('base-config');
        return el ? el.dataset : {};
    }

    function getI18N() {
        const el = document.getElementById('credit-cards-i18n');
        if (!el) return {};
        try {
            return JSON.parse(el.textContent);
        } catch (e) {
            console.error('[CreditCards] Invalid i18n JSON', e);
            return {};
        }
    }

    function getCsrf() {
        return window.getCookie ? window.getCookie('csrftoken') : '';
    }

    function canManage() {
        return getConfig().canManageCreditCards === 'true';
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
        }).then(response => response.json());
    }

    function formatMoney(value) {
        const config = getConfig();
        return window.formatCurrency(
            value,
            config.currencySymbol || '$',
            config.thousandSeparator || ',',
            config.decimalSeparator || '.'
        );
    }

    function escapeHtml(text) {
        return String(text == null ? '' : text)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function formatDueLabel(day) {
        const pattern = getI18N().closesOnDay || 'Closes on day %(day)s';
        return pattern.replace('%(day)s', day);
    }

    function parseJsonAttr(row, attrName, fallback) {
        const raw = row.getAttribute(attrName);
        if (!raw) return fallback;
        try {
            return JSON.parse(raw);
        } catch (e) {
            return fallback;
        }
    }

    // ---------- Paid button styling & badges ----------

    function applyPaidButtonStyle(btn, isPaid) {
        if (!btn) return;
        const i18n = getI18N();
        btn.setAttribute('data-paid-state', isPaid ? 'true' : 'false');
        const labelEl = btn.querySelector('.pay-bill-label') || btn.querySelector('span:last-child');
        if (labelEl) {
            labelEl.textContent = isPaid ? (i18n.billPaid || 'Paid') : (i18n.payAction || 'Pay');
        }
        const greenClasses = ['bg-green-600', 'text-white', 'border-green-600', 'hover:bg-green-700'];
        const transparentClasses = [
            'bg-transparent', 'text-green-600', 'dark:text-green-400',
            'border-green-600', 'border-green-600/60',
            'hover:bg-green-50', 'dark:hover:bg-green-900/20'
        ];
        if (isPaid) {
            transparentClasses.forEach(c => btn.classList.remove(c));
            btn.classList.add('border');
            greenClasses.forEach(c => btn.classList.add(c));
        } else {
            greenClasses.forEach(c => btn.classList.remove(c));
            btn.classList.add('border', 'bg-transparent', 'text-green-600', 'dark:text-green-400',
                'border-green-600/60', 'hover:bg-green-50', 'dark:hover:bg-green-900/20');
        }
    }

    function paidBadgesHtml(cardCycle, includeAmount) {
        const i18n = getI18N();
        const paymentsHere = Array.isArray(cardCycle && cardCycle.payments_here)
            ? cardCycle.payments_here : [];
        const billPaid = cardCycle ? cardCycle.bill_paid : null;
        const selectedPeriod = getConfig().selectedPeriod || '';

        if (paymentsHere.length > 0) {
            return paymentsHere.map(function (p) {
                const labelText = includeAmount
                    ? escapeHtml(i18n.billPaid || 'Paid') + ': ' +
                      escapeHtml(i18n.billLabel || 'Bill') + ' ' +
                      escapeHtml(p.bill_label) + ' (' + formatMoney(p.amount) + ')'
                    : escapeHtml(i18n.billPaid || 'Paid') + ': ' + escapeHtml(p.bill_label);
                return '<a href="' + escapeHtml(p.bill_url) + '"' +
                    ' data-paid-bill-link="' + escapeHtml(p.bill_period) + '"' +
                    ' class="card-paid-badge inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-green-50 dark:bg-green-900/30 text-green-700 dark:text-green-300 border border-green-300 dark:border-green-700 font-medium text-xs hover:bg-green-100 dark:hover:bg-green-900/50 transition-colors"' +
                    ' title="' + escapeHtml(i18n.openPaidBill || 'Open paid bill') + '">' +
                    '<span class="material-symbols-outlined text-sm">check_circle</span>' +
                    '<span>' + labelText + '</span>' +
                    '<span class="material-symbols-outlined text-xs">open_in_new</span></a>';
            }).join('');
        }

        if (billPaid && (!includeAmount || billPaid.paid_in_period !== selectedPeriod)) {
            return '<a href="' + escapeHtml(billPaid.paid_in_url) + '"' +
                ' data-paid-period-link="' + escapeHtml(billPaid.paid_in_period) + '"' +
                ' class="card-bill-settled-badge inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-green-50 dark:bg-green-900/30 text-green-600 dark:text-green-400 font-medium text-xs hover:underline"' +
                ' title="' + escapeHtml(i18n.viewPaymentPeriod || 'View payment period') + '">' +
                '<span class="material-symbols-outlined text-sm">task_alt</span>' +
                '<span>' + escapeHtml(i18n.paidIn || 'Paid in') + ' ' +
                escapeHtml(billPaid.paid_in_label) + '</span></a>';
        }
        return '';
    }

    function renderPendingBills(cardCycle) {
        const listEl = document.getElementById('card-pending-bills-list');
        if (!listEl) return;
        const i18n = getI18N();
        const pending = Array.isArray(cardCycle && cardCycle.pending_bills)
            ? cardCycle.pending_bills : [];
        const countEl = document.getElementById('card-pending-bills-count');
        const totalEl = document.getElementById('card-pending-bills-total');

        if (countEl) {
            countEl.textContent = String(pending.length);
            countEl.classList.toggle('hidden', pending.length === 0);
        }
        if (totalEl) {
            if (pending.length >= 2) {
                totalEl.textContent = formatMoney(cardCycle.pending_bills_total || '0.00');
                totalEl.classList.remove('hidden');
            } else {
                totalEl.classList.add('hidden');
            }
        }

        if (!pending.length) {
            listEl.innerHTML =
                '<div class="flex items-center gap-1.5 text-xs text-green-700 dark:text-green-400 py-1">' +
                '<span class="material-symbols-outlined text-base">check_circle</span>' +
                '<span>' + escapeHtml(i18n.allBillsPaid || 'All bills paid') + '</span>' +
                '</div>';
            return;
        }

        listEl.innerHTML = pending.map(function (bill) {
            const borderCls = bill.is_current_period
                ? 'border-primary/40 bg-white dark:bg-gray-800'
                : 'border-slate-200/80 dark:border-gray-700 bg-white/80 dark:bg-gray-800/70';
            const badge = bill.is_closed
                ? '<span class="inline-flex items-center px-1.5 py-0.5 rounded bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-300 text-[10px] font-semibold shrink-0">' +
                  escapeHtml(i18n.billClosedBadge || 'Closed') + '</span>'
                : '<span class="inline-flex items-center px-1.5 py-0.5 rounded bg-sky-100 dark:bg-sky-900/40 text-sky-700 dark:text-sky-300 text-[10px] font-semibold shrink-0">' +
                  escapeHtml(i18n.billOpen || 'Open') + '</span>';
            return '<a href="' + escapeHtml(bill.bill_url) + '"' +
                ' class="flex items-center justify-between gap-2 px-2.5 py-2 rounded-lg border text-xs transition-colors ' + borderCls + ' hover:border-primary/60 hover:bg-white dark:hover:bg-gray-800"' +
                ' title="' + escapeHtml(i18n.openBill || 'Open bill') + '">' +
                '<span class="flex items-center gap-1.5 min-w-0">' +
                '<span class="font-medium text-slate-800 dark:text-slate-100 truncate">' +
                escapeHtml(i18n.billLabel || 'Bill') + ' ' + escapeHtml(bill.bill_label) +
                '</span> ' + badge + '</span>' +
                '<span class="flex items-center gap-1 shrink-0">' +
                '<span class="font-semibold tabular-nums text-slate-800 dark:text-slate-100">' + formatMoney(bill.total) + '</span>' +
                '<span class="material-symbols-outlined text-sm text-slate-400">open_in_new</span>' +
                '</span></a>';
        }).join('');
    }

    function updateCardPagePaidUI(cardCycle) {
        if (!cardCycle) return;
        const isPaid = !!cardCycle.paid_toggle_on;
        applyPaidButtonStyle(document.getElementById('pay-bill-btn'), isPaid);
        applyPaidButtonStyle(document.getElementById('pay-bill-btn-mobile'), isPaid);

        const html = paidBadgesHtml(cardCycle, true);
        const desktopContainer = document.getElementById('card-paid-bills-container');
        if (desktopContainer) desktopContainer.innerHTML = html;
        const mobileContainer = document.getElementById('card-paid-bills-container-mobile');
        if (mobileContainer) mobileContainer.innerHTML = html;

        renderPendingBills(cardCycle);

        if (window.FLOWGROUP_CONFIG &&
            typeof cardCycle.is_bill_locked === 'boolean' &&
            cardCycle.is_bill_locked !== window.FLOWGROUP_CONFIG.isBillLocked &&
            typeof window.setBillLockedState === 'function') {
            window.setBillLockedState(cardCycle.is_bill_locked);
        }
    }

    // ---------- row rendering (Dashboard Credit Cards box) ----------

    function setCycleAttributes(row, card) {
        const paidOn = typeof card.paid_toggle_on !== 'undefined'
            ? !!card.paid_toggle_on
            : row.getAttribute('data-paid-toggle') === 'true';
        row.setAttribute('data-paid-toggle', paidOn ? 'true' : 'false');

        if (typeof card.is_bill_locked !== 'undefined') {
            row.setAttribute('data-card-bill-locked', card.is_bill_locked ? 'true' : 'false');
        }
        if (typeof card.paid_here_total !== 'undefined') {
            row.setAttribute('data-paid-here-total', card.paid_here_total || '0.00');
        }
        if (typeof card.payments_here !== 'undefined') {
            row.setAttribute('data-payments-here', JSON.stringify(card.payments_here || []));
        }
        if (typeof card.bill_paid !== 'undefined') {
            if (card.bill_paid) {
                row.setAttribute('data-bill-paid', JSON.stringify(card.bill_paid));
            } else {
                row.removeAttribute('data-bill-paid');
            }
        }
    }

    function buildRow(card) {
        const tr = document.createElement('tr');
        tr.id = 'credit-card-' + card.id;
        tr.setAttribute('data-card-id', card.id);
        tr.setAttribute('data-card-name', card.name);
        tr.setAttribute('data-card-due-day', card.due_day == null ? '' : card.due_day);
        tr.setAttribute('data-card-last4', card.card_last4 || '');
        tr.setAttribute('data-card-brand', card.card_brand || '');
        tr.setAttribute('data-amazon-pending-count', card.amazon_pending_count || 0);
        tr.setAttribute('data-card-shared', card.is_shared ? 'true' : 'false');
        tr.setAttribute('data-card-closed', card.closed ? 'true' : 'false');
        tr.setAttribute('data-card-overdue', card.bill_overdue ? 'true' : 'false');
        tr.setAttribute('data-card-order', card.order || 0);
        setCycleAttributes(tr, card);
        tr.setAttribute('draggable', 'true');
        tr.className = 'draggable-card-row cursor-pointer hover:bg-slate-50 dark:hover:bg-gray-700/50';
        tr.innerHTML = rowInnerHtml(card);
        return tr;
    }

    function cardFromRow(row) {
        const dueDay = row.getAttribute('data-card-due-day');
        return {
            id: row.getAttribute('data-card-id'),
            name: row.getAttribute('data-card-name') || '',
            due_day: dueDay === '' || dueDay === null ? null : Number(dueDay),
            card_last4: row.getAttribute('data-card-last4') || '',
            card_brand: row.getAttribute('data-card-brand') || '',
            amazon_pending_count: Number(row.getAttribute('data-amazon-pending-count') || 0),
            closed: row.getAttribute('data-card-closed') === 'true',
            bill_overdue: row.getAttribute('data-card-overdue') === 'true',
            is_bill_locked: row.getAttribute('data-card-bill-locked') === 'true',
            paid_here_total: row.getAttribute('data-paid-here-total') || '0.00',
            paid_toggle_on: row.getAttribute('data-paid-toggle') === 'true',
            payments_here: parseJsonAttr(row, 'data-payments-here', []),
            bill_paid: parseJsonAttr(row, 'data-bill-paid', null)
        };
    }

    function renderInfoCell(row) {
        const cell = row.querySelector('td.card-info-cell');
        if (cell) cell.innerHTML = infoCellHtml(cardFromRow(row));
    }

    function infoCellHtml(card) {
        const i18n = getI18N();
        let dueLine;
        if (card.due_day != null) {
            dueLine = '<span class="text-gray-500 dark:text-gray-400">' +
                formatDueLabel(card.due_day) + '</span>';
        } else {
            dueLine = '<span class="text-amber-600 dark:text-amber-400 font-medium inline-flex items-center gap-1">' +
                '<span class="material-symbols-outlined text-sm">warning</span>' +
                escapeHtml(i18n.setClosingDate || 'Set closing date') + '</span>';
        }
        const brandLabels = {
            VISA: 'Visa',
            MASTERCARD: 'Mastercard',
            AMEX: 'American Express',
            DISCOVER: 'Discover',
            ELO: 'Elo',
            OTHER: 'Other'
        };
        let last4Badge = '';
        if (card.card_last4) {
            const brandTxt = card.card_brand && brandLabels[card.card_brand] ? brandLabels[card.card_brand] + ' ' : '';
            last4Badge = ' <span class="text-[11px] font-normal px-1.5 py-0.5 rounded bg-slate-100 dark:bg-gray-700 text-slate-600 dark:text-slate-300">' +
                escapeHtml(brandTxt) + '•••• ' + escapeHtml(card.card_last4) + '</span>';
        }
        const pendingCount = Number(card.amazon_pending_count || 0);
        const amazonBadge = pendingCount > 0
            ? ' <span class="text-[11px] font-semibold px-1.5 py-0.5 rounded bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-300 border border-amber-300 dark:border-amber-700">Amazon: ' + pendingCount + '</span>'
            : '';
        return '<div class="font-medium flex items-center gap-2 flex-wrap"><span>' + escapeHtml(card.name) + '</span>' +
            last4Badge + amazonBadge + '</div>' +
            '<div class="card-due-info text-xs flex items-center gap-2 flex-wrap mt-0.5">' +
            dueLine + '</div>';
    }

    function paidToggleBtnHtml(card) {
        const i18n = getI18N();
        const isPaid = !!card.paid_toggle_on;
        const cls = isPaid
            ? 'bg-green-600 text-white border border-green-600 hover:bg-green-700'
            : 'bg-transparent text-green-600 dark:text-green-400 border border-green-600/60 hover:bg-green-50 dark:hover:bg-green-900/20';
        return '<button type="button" data-action="pay-credit-card-bill"' +
            ' data-card-id="' + card.id + '"' +
            ' data-paid-state="' + (isPaid ? 'true' : 'false') + '"' +
            ' class="inline-flex items-center gap-1 px-2 py-1 rounded text-xs font-medium transition-colors ' + cls + '"' +
            ' title="' + escapeHtml(i18n.payBill || 'Register or revert bill payment') + '">' +
            '<span class="material-symbols-outlined text-base">payments</span>' +
            '<span class="pay-bill-label">' + escapeHtml(isPaid ? (i18n.billPaid || 'Paid') : (i18n.payAction || 'Pay')) + '</span></button>';
    }

    function rowInnerHtml(card) {
        const i18n = getI18N();
        const manage = canManage();
        const manageButtons = manage
            ? paidToggleBtnHtml(card) +
              '<button type="button" data-action="edit-credit-card" data-card-id="' + card.id + '" class="p-1 rounded hover:bg-gray-100 dark:hover:bg-gray-700 text-blue-600 dark:text-blue-500" title="' + escapeHtml(i18n.editCardTitle || 'Edit card') + '">' +
              '<span class="material-symbols-outlined text-lg">edit</span></button>' +
              '<button type="button" data-action="delete-credit-card" data-card-id="' + card.id + '" class="p-1 rounded hover:bg-gray-100 dark:hover:bg-gray-700 text-red-600 dark:text-red-500" title="' + escapeHtml(i18n.deleteCardTitle || 'Delete card') + '">' +
              '<span class="material-symbols-outlined text-lg">delete</span></button>'
            : '';
        const paidHereTotal = card.paid_here_total != null ? card.paid_here_total : '0.00';
        const isLocked = !!card.is_bill_locked;
        const billStateLabel = isLocked ? (i18n.closedBillLabel || 'Closed bill') : (i18n.openBillLabel || 'Open bill');
        const hasNextBill = card.next_bill_total !== null && typeof card.next_bill_total !== 'undefined';
        const nextBillHtml = hasNextBill
            ? '<div data-card-next-total="' + escapeHtml(card.next_bill_total) + '">' +
              '<span class="text-gray-500 dark:text-gray-400 font-normal">' + escapeHtml(i18n.nextBill || 'Next bill') + ':</span> ' +
              '<span class="card-next-bill-amount text-blue-600 dark:text-blue-400 font-semibold">' + formatMoney(card.next_bill_total) + '</span>' +
              '</div>'
            : '';
        return (
            '<td class="px-2 py-4 text-center drag-handle-cell-card">' +
            '<span class="material-symbols-outlined text-gray-400 dark:text-gray-500 drag-handle-card cursor-grab active:cursor-grabbing">drag_indicator</span></td>' +
            '<td class="card-info-cell py-3 px-3 text-sm text-[#0d171b] dark:text-white">' +
            infoCellHtml(card) + '</td>' +
            '<td class="py-3 px-3 text-xs text-right space-y-1 whitespace-nowrap">' +
            '<div data-card-paid-total="' + escapeHtml(paidHereTotal) + '">' +
            '<span class="text-gray-500 dark:text-gray-400 font-normal">' + escapeHtml(i18n.paidBillLabel || 'Paid bill') + ':</span> ' +
            '<span class="card-paid-amount text-red-600 dark:text-red-400 font-semibold">' + formatMoney(paidHereTotal) + '</span>' +
            '</div>' +
            '<div data-card-total="' + card.bill_total + '" data-card-bill-closed="' + (isLocked ? 'true' : 'false') + '">' +
            '<span class="card-bill-state-label text-gray-500 dark:text-gray-400 font-normal">' + escapeHtml(billStateLabel) + ':</span> ' +
            '<span class="card-bill-amount text-orange-600 dark:text-orange-400 font-semibold">' + formatMoney(card.bill_total) + '</span>' +
            '</div>' +
            nextBillHtml +
            '</td>' +
            '<td class="py-3 px-2 text-center whitespace-nowrap mobile-hide-column">' +
            '<div class="flex items-center justify-center gap-1">' +
            manageButtons +
            '</div></td>'
        );
    }

    // Canonical card definition (payload level): a card is a credit-card
    // FlowGroup that is not linked to another card.
    function isCardPayload(data) {
        return !!(data && data.is_credit_card &&
            (data.linked_card_id === null || typeof data.linked_card_id === 'undefined' ||
                data.is_card === true));
    }

    function updateRowFromPayload(row, card) {
        row.setAttribute('data-card-name', card.name);
        row.setAttribute('data-card-due-day',
            card.due_day == null ? '' : card.due_day);
        if (typeof card.card_last4 !== 'undefined') {
            row.setAttribute('data-card-last4', card.card_last4 || '');
        }
        if (typeof card.card_brand !== 'undefined') {
            row.setAttribute('data-card-brand', card.card_brand || '');
        }
        if (typeof card.amazon_pending_count !== 'undefined') {
            row.setAttribute('data-amazon-pending-count', card.amazon_pending_count || 0);
        }
        if (typeof card.is_shared !== 'undefined') {
            row.setAttribute('data-card-shared', card.is_shared ? 'true' : 'false');
        }
        if (typeof card.closed !== 'undefined') {
            row.setAttribute('data-card-closed', card.closed ? 'true' : 'false');
        }
        if (typeof card.bill_overdue !== 'undefined') {
            row.setAttribute('data-card-overdue', card.bill_overdue ? 'true' : 'false');
        }
        setCycleAttributes(row, card);
        renderInfoCell(row);
        const i18n = getI18N();
        if (typeof card.paid_here_total !== 'undefined') {
            const paidWrap = row.querySelector('[data-card-paid-total]');
            const paidAmt = row.querySelector('.card-paid-amount');
            if (paidWrap) paidWrap.setAttribute('data-card-paid-total', card.paid_here_total || '0.00');
            if (paidAmt) paidAmt.textContent = formatMoney(card.paid_here_total || '0.00');
        }
        const totalCell = row.querySelector('[data-card-total]');
        if (typeof card.bill_total !== 'undefined' && totalCell) {
            totalCell.setAttribute('data-card-total', card.bill_total);
            const billAmtEl = totalCell.querySelector('.card-bill-amount');
            if (billAmtEl) {
                billAmtEl.textContent = formatMoney(card.bill_total);
            } else {
                totalCell.textContent = formatMoney(card.bill_total);
            }
        }
        if (typeof card.is_bill_locked !== 'undefined' && totalCell) {
            const isLocked = !!card.is_bill_locked;
            totalCell.setAttribute('data-card-bill-closed', isLocked ? 'true' : 'false');
            const stateLabel = totalCell.querySelector('.card-bill-state-label');
            if (stateLabel) {
                stateLabel.textContent = (isLocked ? (i18n.closedBillLabel || 'Closed bill') : (i18n.openBillLabel || 'Open bill')) + ':';
            }
        }
        if (typeof card.next_bill_total !== 'undefined') {
            let nextEl = row.querySelector('[data-card-next-total]');
            if (card.next_bill_total === null) {
                if (nextEl) nextEl.remove();
            } else {
                const labelText = (i18n.nextBill || 'Next bill') + ':';
                const amtText = formatMoney(card.next_bill_total);
                if (!nextEl && totalCell && totalCell.parentElement) {
                    nextEl = document.createElement('div');
                    nextEl.innerHTML = '<span class="text-gray-500 dark:text-gray-400 font-normal"></span> ' +
                        '<span class="card-next-bill-amount text-blue-600 dark:text-blue-400 font-semibold"></span>';
                    totalCell.parentElement.appendChild(nextEl);
                }
                if (nextEl) {
                    nextEl.setAttribute('data-card-next-total', card.next_bill_total);
                    const lbl = nextEl.querySelector('span:first-child');
                    const val = nextEl.querySelector('.card-next-bill-amount');
                    if (lbl) lbl.textContent = labelText;
                    if (val) val.textContent = amtText;
                }
            }
        }
        const paidBtn = row.querySelector('[data-action="pay-credit-card-bill"]');
        if (paidBtn) {
            applyPaidButtonStyle(paidBtn, row.getAttribute('data-paid-toggle') === 'true');
        }
    }

    function upsertRow(card) {
        const tbody = document.getElementById('credit-cards-body');
        if (!tbody) return;
        const existing = document.getElementById('credit-card-' + card.id);
        const row = buildRow(card);
        if (existing) {
            existing.replaceWith(row);
        } else {
            const emptyRow = tbody.querySelector('td[colspan]');
            if (emptyRow) emptyRow.parentElement.remove();
            tbody.appendChild(row);
            bindRowDrag(row);
        }
    }

    function removeRow(cardId) {
        const row = document.getElementById('credit-card-' + cardId);
        if (row) {
            row.remove();
            ensureEmptyState();
            return true;
        }
        return false;
    }

    function ensureEmptyState() {
        const tbody = document.getElementById('credit-cards-body');
        if (!tbody) return;
        if (!tbody.querySelector('tr[data-card-id]')) {
            const tr = document.createElement('tr');
            tr.innerHTML = '<td colspan="4" class="py-4 px-4 text-center text-gray-500">' +
                (getI18N().noCards || 'No credit cards yet.') + '</td>';
            tbody.appendChild(tr);
        }
    }

    // ---------- totals refresh ----------

    let _refreshTimer = null;
    let _refreshNeedsSummary = false;

    function scheduleTotalsAndBalanceRefresh(includeSummary) {
        if (includeSummary) {
            _refreshNeedsSummary = true;
        }
        if (_refreshTimer) {
            clearTimeout(_refreshTimer);
        }
        _refreshTimer = setTimeout(function () {
            const runSummary = _refreshNeedsSummary;
            _refreshTimer = null;
            _refreshNeedsSummary = false;
            refreshTotals();
            refreshDashboardBalance();
            if (runSummary && typeof window.updateSummary === 'function') {
                window.updateSummary();
            }
        }, 200);
    }

    function refreshDashboardBalance() {
        if (document.getElementById('credit-cards-body') && typeof window.updateBalanceSheet === 'function') {
            window.updateBalanceSheet();
        }
    }

    function refreshTotals() {
        const config = getConfig();
        const url = config.urlCreditCardList;
        if (!url) return;
        const params = new URLSearchParams({ include_totals: '1' });
        const period = config.selectedPeriod || '';
        const currency = config.activeCurrency || '';
        if (period) params.append('period', period);
        if (currency) params.append('currency', currency);
        fetch(url + '?' + params.toString(), {
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
            .then(response => response.json())
            .then(data => {
                if (data.status !== 'success') return;
                data.credit_cards.forEach(card => {
                    const row = document.getElementById('credit-card-' + card.id);
                    if (!row) {
                        if (canManage() || card.is_shared) upsertRow(card);
                        return;
                    }
                    updateRowFromPayload(row, card);
                });
            })
            .catch(error => console.error('[CreditCards] refreshTotals failed', error));
    }

    // ---------- Add/Edit card modal ----------

    function openCardModal(mode, row) {
        const i18n = getI18N();
        const isEdit = mode === 'edit';
        const cardId = isEdit ? row.getAttribute('data-card-id') : '';
        const name = isEdit ? row.getAttribute('data-card-name') : '';
        const dueDay = isEdit ? row.getAttribute('data-card-due-day') : '';
        const cardLast4 = isEdit ? (row.getAttribute('data-card-last4') || '') : '';
        const cardBrand = isEdit ? (row.getAttribute('data-card-brand') || '') : '';
        const shared = isEdit ? row.getAttribute('data-card-shared') === 'true' : false;

        const brandOptions = [
            ['', '—'],
            ['VISA', 'Visa'],
            ['MASTERCARD', 'Mastercard'],
            ['AMEX', 'American Express'],
            ['DISCOVER', 'Discover'],
            ['ELO', 'Elo'],
            ['OTHER', 'Other']
        ].map(function (pair) {
            return '<option value="' + pair[0] + '"' + (cardBrand === pair[0] ? ' selected' : '') + '>' + escapeHtml(pair[1]) + '</option>';
        }).join('');

        const formHtml =
            '<div class="space-y-4 text-left">' +
            '<div><label class="block text-sm font-medium text-slate-700 dark:text-slate-200 mb-1">' + escapeHtml(i18n.cardName) + '</label>' +
            '<input type="text" id="credit-card-name" data-field="name" class="w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2" value="' + escapeHtml(name) + '"></div>' +
            '<div class="flex items-center"><input type="checkbox" id="credit-card-shared" class="h-4 w-4 text-primary focus:ring-primary border-gray-300 rounded"' + (shared ? ' checked' : '') + '>' +
            '<label for="credit-card-shared" class="ml-2 text-sm font-medium text-slate-700 dark:text-slate-300">' + escapeHtml(i18n.shared) + '</label></div>' +
            '<div><label class="block text-sm font-medium text-slate-700 dark:text-slate-200 mb-1">' + escapeHtml(i18n.dueDate) + '</label>' +
            '<input type="hidden" id="credit-card-due-day" value="' + escapeHtml(dueDay) + '">' +
            '<button type="button" data-closing-picker-target="credit-card-due-day" class="w-24 h-[42px] px-2.5 border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 hover:border-primary focus:ring-2 focus:ring-primary/30 focus:border-primary text-slate-800 dark:text-slate-200 inline-flex items-center justify-center gap-1.5 transition-colors cursor-pointer">' +
            '<svg class="w-4 h-4 text-primary shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">' +
            '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 7V3m8 4V3m-9 8h10M5 21h14a2 2 0 002-2V7a2 2 0 00-2-2H5a2 2 0 00-2 2v12a2 2 0 002 2z" />' +
            '</svg>' +
            '<span class="closing-day-display text-sm font-semibold tabular-nums">' + (dueDay ? escapeHtml(dueDay) : escapeHtml(i18n.closingDayPlaceholder || '--')) + '</span>' +
            '</button>' +
            '<p class="text-xs text-gray-500 dark:text-gray-400 mt-1">' + escapeHtml(i18n.dueDayHint) + '</p></div>' +
            '<div class="grid grid-cols-2 gap-3">' +
            '<div><label class="block text-sm font-medium text-slate-700 dark:text-slate-200 mb-1">' + escapeHtml(i18n.cardBrand || 'Card brand (optional)') + '</label>' +
            '<select id="credit-card-brand" class="w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2">' + brandOptions + '</select></div>' +
            '<div><label class="block text-sm font-medium text-slate-700 dark:text-slate-200 mb-1">' + escapeHtml(i18n.cardLast4 || 'Last 4 digits (optional)') + '</label>' +
            '<input type="text" maxlength="4" inputmode="numeric" id="credit-card-last4" placeholder="1234" class="w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2 text-center tracking-widest" value="' + escapeHtml(cardLast4) + '"></div>' +
            '</div>' +
            '<p class="text-xs text-gray-500 dark:text-gray-400 -mt-2">' + escapeHtml(i18n.cardLast4Hint || 'Used to match imported Amazon purchases') + '</p>' +
            '</div>';

        window.GenericModal.show({
            type: 'info',
            title: isEdit ? i18n.editCard : i18n.addCard,
            message: formHtml,
            buttons: [
                {
                    text: i18n.save,
                    primary: true,
                    onClick: function () { submitCardModal(isEdit, cardId); }
                },
                { text: i18n.cancel, primary: false }
            ]
        });
    }

    function submitCardModal(isEdit, cardId) {
        const i18n = getI18N();
        const nameInput = document.getElementById('credit-card-name');
        const dueDayInput = document.getElementById('credit-card-due-day');
        if (!nameInput || !dueDayInput) return;

        const name = nameInput.value.trim();
        const dueDay = Number(dueDayInput.value);
        if (!name) {
            window.GenericModal.alert(i18n.errorNameRequired);
            return;
        }
        if (!Number.isInteger(dueDay) || dueDay < 1 || dueDay > 28) {
            window.GenericModal.alert(i18n.errorInvalidDueDay);
            return;
        }

        const cardLast4El = document.getElementById('credit-card-last4');
        const cardBrandEl = document.getElementById('credit-card-brand');
        const cardLast4 = cardLast4El ? cardLast4El.value.trim() : '';
        const cardBrand = cardBrandEl ? cardBrandEl.value.trim() : '';
        if (cardLast4 && !/^\d{4}$/.test(cardLast4)) {
            window.GenericModal.alert(i18n.errorInvalidLast4 || 'Last 4 digits must be exactly 4 numbers.');
            return;
        }

        const payload = {
            name: name,
            due_day: dueDay,
            card_last4: cardLast4,
            card_brand: cardBrand,
            is_shared: document.getElementById('credit-card-shared').checked
        };

        if (isEdit) {
            payload.credit_card_id = cardId;
            payload.source = 'bill_edit';
            ajaxPost(getConfig().urlCreditCardUpdate, payload)
                .then(data => {
                    if (data.error) {
                        window.GenericModal.alert(data.error);
                        return;
                    }
                    if (data.credit_card) {
                        upsertRow(withTotalFromRow(data.credit_card));
                        refreshTotals();
                        refreshDashboardBalance();
                    }
                })
                .catch(() => window.GenericModal.alert(i18n.errorNetwork));
        } else {
            ajaxPost(getConfig().urlCreditCardCreate, payload)
                .then(data => {
                    if (data.error) {
                        window.GenericModal.alert(data.error);
                        return;
                    }
                    if (data.credit_card) {
                        upsertRow(withTotalFromRow(data.credit_card));
                        refreshTotals();
                        refreshDashboardBalance();
                    }
                })
                .catch(() => window.GenericModal.alert(i18n.errorNetwork));
        }
    }

    function withTotalFromRow(card) {
        const row = document.getElementById('credit-card-' + card.id);
        const totalEl = row ? row.querySelector('[data-card-total]') : null;
        card.bill_total = totalEl ? totalEl.getAttribute('data-card-total') : '0.00';
        card.next_bill_total = null;
        return card;
    }

    function deleteCard(row) {
        const i18n = getI18N();
        const cardId = row.getAttribute('data-card-id');
        window.GenericModal.confirm(i18n.deleteCardConfirm).then(confirmed => {
            if (!confirmed) return;
            const base = getConfig().urlCreditCardDelete;
            const url = base.replace('/0/', '/' + cardId + '/');
            fetch(url, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': getCsrf(),
                    'X-Requested-With': 'XMLHttpRequest'
                }
            })
                .then(response => response.json())
                .then(data => {
                    if (data.error) {
                        window.GenericModal.alert(data.error);
                        return;
                    }
                    if (removeRow(cardId)) {
                        refreshDashboardBalance();
                    }
                })
                .catch(() => window.GenericModal.alert(i18n.errorNetwork));
        });
    }

    // ---------- Paid toggle modal (v1.8.2) ----------

    function getPaidInPeriod() {
        return getConfig().selectedPeriod || '';
    }

    function updateSelectedTotalBanner(billsByPeriod) {
        const banner = document.getElementById('pay-bill-selected-total');
        if (!banner) return;
        const i18n = getI18N();
        const checked = Array.from(
            document.querySelectorAll('input[name="pay-bill-period"]:checked')
        );
        if (checked.length === 0) {
            banner.textContent = i18n.noneSelectedRevert ||
                'No bills selected (saving will revert payments in this period)';
            banner.className = 'text-xs text-amber-600 dark:text-amber-400 font-medium pt-1';
            return;
        }
        let sum = 0;
        checked.forEach(cb => {
            const b = billsByPeriod[cb.value];
            if (b) sum += parseFloat(b.total || '0');
        });
        banner.textContent = (i18n.selectedTotal || 'Selected total') + ': ' +
            formatMoney(sum.toFixed(2));
        banner.className = 'text-xs text-green-700 dark:text-green-400 font-semibold pt-1';
    }

    function openPayBillModal(cardId) {
        const i18n = getI18N();
        const url = getConfig().urlCreditCardClosedCycles;
        if (!url || !cardId) return;
        const paidIn = getPaidInPeriod();
        const query = '?card_id=' + encodeURIComponent(cardId) +
            (paidIn ? '&period=' + encodeURIComponent(paidIn) : '');

        fetch(url + query, {
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
            .then(response => response.json())
            .then(data => {
                if (data.error) {
                    window.GenericModal.alert(data.error);
                    return;
                }
                const bills = data.bills || [];
                const effectivePaidIn = data.paid_in_period || paidIn;
                const periodLabel = data.paid_in_label || effectivePaidIn;

                if (!bills.length) {
                    if (data.own_bill_paid) {
                        const own = data.own_bill_paid;
                        const msg = (i18n.alreadyPaidInOtherPeriod ||
                            'The bill for this period was already paid in %(period)s.')
                            .replace('%(period)s', escapeHtml(own.paid_in_label)) +
                            '<div class="mt-3"><a href="' + escapeHtml(own.paid_in_url) +
                            '" class="inline-flex items-center gap-1 text-sm font-medium text-green-600 dark:text-green-400 hover:underline">' +
                            '<span class="material-symbols-outlined text-base">open_in_new</span>' +
                            escapeHtml(i18n.openPaymentPeriod || 'Open payment period') + '</a></div>';
                        window.GenericModal.show({
                            type: 'info',
                            title: i18n.payBillTitle || 'Credit card bill payment',
                            message: '<div class="text-left text-sm">' + msg + '</div>'
                        });
                    } else {
                        window.GenericModal.alert(
                            i18n.noPayableBills || 'No bills available for payment in this period.');
                    }
                    return;
                }

                const hasPaidHere = bills.some(b => !!b.paid);
                let defaultUnpaidPeriod = null;
                if (!hasPaidHere) {
                    const prevOpen = bills.filter(b => b.bill_period !== effectivePaidIn);
                    defaultUnpaidPeriod = prevOpen.length
                        ? prevOpen[prevOpen.length - 1].bill_period
                        : bills[0].bill_period;
                }

                const billsByPeriod = {};
                const listHtml = bills.map(function (bill) {
                    billsByPeriod[bill.bill_period] = bill;
                    const checked = hasPaidHere
                        ? !!bill.paid
                        : (bill.bill_period === defaultUnpaidPeriod);
                    const statusBadge = bill.paid
                        ? '<span class="inline-flex items-center px-1.5 py-0.5 rounded bg-green-100 dark:bg-green-900/40 text-green-700 dark:text-green-300 text-[11px] font-medium">' +
                          escapeHtml(i18n.billPaidHere || 'Paid here') + '</span>'
                        : '<span class="inline-flex items-center px-1.5 py-0.5 rounded bg-slate-100 dark:bg-gray-700 text-slate-600 dark:text-slate-300 text-[11px] font-medium">' +
                          escapeHtml(i18n.billOpen || 'Open') + '</span>';
                    return '<div class="flex items-center justify-between gap-2 p-2.5 rounded-lg border border-slate-200 dark:border-gray-600 hover:bg-slate-50 dark:hover:bg-gray-700/50">' +
                        '<label class="flex items-center gap-2.5 flex-1 cursor-pointer">' +
                        '<input type="checkbox" name="pay-bill-period" value="' + escapeHtml(bill.bill_period) + '"' +
                        (checked ? ' checked' : '') +
                        ' class="h-4 w-4 text-green-600 focus:ring-green-500 rounded border-gray-300">' +
                        '<span class="text-sm flex-1">' +
                        '<span class="font-medium text-slate-800 dark:text-slate-100">' +
                        escapeHtml(i18n.billLabel || 'Bill') + ' ' + escapeHtml(bill.bill_label) +
                        '</span> ' + statusBadge +
                        '<span class="block text-xs text-gray-500 dark:text-gray-400 mt-0.5">' +
                        formatMoney(bill.total) + '</span>' +
                        '</span></label>' +
                        '<a href="' + escapeHtml(bill.bill_url) + '" class="p-1 text-slate-500 hover:text-primary" title="' +
                        escapeHtml(i18n.openPaidBill || 'Open paid bill') + '">' +
                        '<span class="material-symbols-outlined text-base">open_in_new</span></a>' +
                        '</div>';
                }).join('');

                const subtitle = (i18n.selectBillsTitle || 'Select the bill(s) to mark as paid in %(period)s')
                    .replace('%(period)s', periodLabel);

                const buttons = [
                    {
                        text: i18n.confirmPayment || 'Save payment',
                        primary: true,
                        onClick: function () {
                            const selected = Array.from(
                                document.querySelectorAll('input[name="pay-bill-period"]:checked')
                            ).map(cb => cb.value);
                            submitPayBill(cardId, selected, effectivePaidIn);
                        }
                    }
                ];
                if (hasPaidHere) {
                    buttons.push({
                        text: i18n.revertAllPayments || 'Revert payment',
                        primary: false,
                        onClick: function () {
                            submitPayBill(cardId, [], effectivePaidIn);
                        }
                    });
                }
                buttons.push({ text: i18n.cancel || 'Cancel', primary: false });

                window.GenericModal.show({
                    type: 'info',
                    title: (i18n.payBillTitle || 'Credit card bill payment') + ' — ' + data.card_name,
                    message: '<div class="space-y-2 text-left">' +
                        '<p class="text-xs text-gray-500 dark:text-gray-400 mb-2">' + escapeHtml(subtitle) + '</p>' +
                        listHtml +
                        '<div id="pay-bill-selected-total"></div>' +
                        '</div>',
                    buttons: buttons
                });

                updateSelectedTotalBanner(billsByPeriod);
                document.querySelectorAll('input[name="pay-bill-period"]').forEach(function (cb) {
                    cb.addEventListener('change', function () {
                        updateSelectedTotalBanner(billsByPeriod);
                    });
                });
            })
            .catch(() => window.GenericModal.alert(getI18N().errorNetwork));
    }

    function submitPayBill(cardId, billPeriods, paidInOverride) {
        const i18n = getI18N();
        const paidIn = paidInOverride || getPaidInPeriod();
        if (!paidIn) {
            window.GenericModal.alert(i18n.errorMissingPeriod || 'Could not determine the payment period.');
            return;
        }
        ajaxPost(getConfig().urlCreditCardMarkBillPaid, {
            card_id: cardId,
            paid_in_period: paidIn,
            bill_periods: billPeriods
        })
            .then(data => {
                if (data.error) {
                    window.GenericModal.alert(data.error);
                    return;
                }
                if (document.getElementById('credit-cards-body')) {
                    refreshTotals();
                    if (typeof window.updateBalanceSheet === 'function') {
                        window.updateBalanceSheet();
                    }
                    if (typeof window.updateSummary === 'function') {
                        window.updateSummary();
                    }
                }
                if (document.getElementById('pay-bill-btn') && data.card_cycle) {
                    updateCardPagePaidUI(data.card_cycle);
                }
            })
            .catch(() => window.GenericModal.alert(i18n.errorNetwork));
    }

    // ---------- drag-and-drop ordering ----------

    let draggedCardRow = null;

    function bindRowDrag(row) {
        row.addEventListener('dragstart', function (event) {
            draggedCardRow = row;
            event.dataTransfer.effectAllowed = 'move';
            try {
                event.dataTransfer.setData('text/plain', row.id);
            } catch (err) { /* IE compatibility */ }
        });
        row.addEventListener('dragover', function (event) {
            event.preventDefault();
            if (draggedCardRow && draggedCardRow !== row) {
                const rect = row.getBoundingClientRect();
                const after = event.clientY - rect.top > rect.height / 2;
                if (after) {
                    row.parentElement.insertBefore(draggedCardRow, row.nextSibling);
                } else {
                    row.parentElement.insertBefore(draggedCardRow, row);
                }
            }
        });
        row.addEventListener('dragend', persistCardOrder);
    }

    function persistCardOrder() {
        const tbody = document.getElementById('credit-cards-body');
        if (!tbody || !draggedCardRow) return;
        draggedCardRow = null;
        const rows = tbody.querySelectorAll('tr[data-card-id]');
        const groups = [];
        rows.forEach((row, index) => {
            row.setAttribute('data-card-order', index);
            groups.push({
                id: parseInt(row.getAttribute('data-card-id'), 10),
                order: index
            });
        });
        const url = getConfig().urlReorderFlowgroups;
        if (!url) return;
        ajaxPost(url, { groups: groups })
            .then(data => {
                if (data.error) console.error('[CreditCards] reorder failed', data.error);
            })
            .catch(error => console.error('[CreditCards] reorder failed', error));
    }

    function initDragAndDrop() {
        const tbody = document.getElementById('credit-cards-body');
        if (!tbody) return;
        tbody.querySelectorAll('tr[data-card-id]').forEach(bindRowDrag);
        tbody.addEventListener('mousedown', function (event) {
            const row = event.target.closest('tr[data-card-id]');
            if (!row) return;
            row.setAttribute('draggable',
                event.target.closest('.drag-handle-cell-card') ? 'true' : 'false');
        });
    }

    // ---------- Closing day mini-calendar modal (1-28) ----------

    function closeClosingDayPicker() {
        const existing = document.getElementById('closing-day-picker-modal');
        if (existing) existing.remove();
    }

    function openClosingDayPicker(targetInputId, triggerBtn) {
        const input = document.getElementById(targetInputId);
        if (!input || input.disabled) return;
        closeClosingDayPicker();

        const i18n = getI18N();
        const currentVal = parseInt(input.value, 10);
        const overlay = document.createElement('div');
        overlay.id = 'closing-day-picker-modal';
        overlay.className = 'fixed inset-0 z-[70] flex items-center justify-center bg-slate-900/50 backdrop-blur-[1px] p-4';
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', i18n.closingDayTitle || 'Closing Day');

        let daysHtml = '';
        for (let d = 1; d <= 28; d++) {
            const isSelected = d === currentVal;
            const dayCls = isSelected
                ? 'bg-primary text-white font-bold shadow-sm border-primary'
                : 'bg-slate-50 dark:bg-gray-700/70 text-slate-700 dark:text-slate-200 border-slate-200 dark:border-gray-600 hover:border-primary hover:bg-primary/10 hover:text-primary';
            daysHtml += '<button type="button" data-closing-day-value="' + d + '"' +
                ' class="h-9 rounded-lg border text-sm tabular-nums transition-colors cursor-pointer ' + dayCls + '">' +
                d + '</button>';
        }

        overlay.innerHTML =
            '<div class="w-full max-w-[300px] rounded-2xl bg-white dark:bg-gray-800 shadow-2xl border border-slate-200 dark:border-gray-700 p-4">' +
            '<div class="flex items-center justify-between gap-2 mb-1">' +
            '<div class="flex items-center gap-1.5">' +
            '<svg class="w-5 h-5 text-primary shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">' +
            '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 7V3m8 4V3m-9 8h10M5 21h14a2 2 0 002-2V7a2 2 0 00-2-2H5a2 2 0 00-2 2v12a2 2 0 002 2z" />' +
            '</svg>' +
            '<h3 class="text-base font-bold text-[#0d171b] dark:text-white">' + escapeHtml(i18n.closingDayTitle || 'Closing Day') + '</h3>' +
            '</div>' +
            '<button type="button" data-closing-picker-close="true" class="p-1 rounded-lg text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-gray-700 transition-colors" aria-label="' + escapeHtml(i18n.cancel || 'Cancel') + '">' +
            '<span class="material-symbols-outlined text-lg">close</span>' +
            '</button>' +
            '</div>' +
            '<p class="text-xs text-slate-500 dark:text-slate-400 mb-3">' + escapeHtml(i18n.selectClosingDay || 'Select the closing day (1-28)') + '</p>' +
            '<div class="grid grid-cols-7 gap-1.5">' + daysHtml + '</div>' +
            '</div>';

        overlay.addEventListener('click', function (event) {
            if (event.target === overlay || event.target.closest('[data-closing-picker-close]')) {
                closeClosingDayPicker();
                return;
            }
            const dayBtn = event.target.closest('[data-closing-day-value]');
            if (!dayBtn) return;
            const chosen = dayBtn.getAttribute('data-closing-day-value');
            input.value = chosen;
            input.dispatchEvent(new Event('change', { bubbles: true }));
            const display = triggerBtn ? triggerBtn.querySelector('.closing-day-display') : null;
            if (display) display.textContent = chosen;
            closeClosingDayPicker();
        });

        document.body.appendChild(overlay);
    }

    document.addEventListener('click', function (event) {
        const trigger = event.target.closest('[data-closing-picker-target]');
        if (!trigger || trigger.disabled) return;
        event.preventDefault();
        openClosingDayPicker(trigger.getAttribute('data-closing-picker-target'), trigger);
    });

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && document.getElementById('closing-day-picker-modal')) {
            closeClosingDayPicker();
        }
    });

    // ---------- action dispatch (CSP-safe, delegated) ----------

    document.addEventListener('click', function (event) {
        const button = event.target.closest('[data-action]');
        if (!button) return;
        const action = button.getAttribute('data-action');
        const row = button.closest('tr[data-card-id]');

        switch (action) {
            case 'add-credit-card':
                event.preventDefault();
                openCardModal('create');
                break;
            case 'edit-credit-card':
                event.preventDefault();
                if (row) openCardModal('edit', row);
                break;
            case 'pay-credit-card-bill':
                event.preventDefault();
                openPayBillModal(button.getAttribute('data-card-id') ||
                    (row ? row.getAttribute('data-card-id') : ''));
                break;
            case 'delete-credit-card':
                event.preventDefault();
                if (row) deleteCard(row);
                break;
            default:
                break;
        }
    });

    // Row click opens the card's FlowGroup page (links/actions/handle excluded)
    document.addEventListener('click', function (event) {
        if (event.target.closest('a[href]')) return;
        if (event.target.closest('[data-action]')) return;
        if (event.target.closest('.drag-handle-cell-card')) return;
        const row = event.target.closest('#credit-cards-body tr[data-card-id]');
        if (!row) return;
        const cfg = getConfig();
        const base = cfg.urlEditFlowGroupBase;
        if (!base) return;
        const cardId = row.getAttribute('data-card-id');
        const period = cfg.selectedPeriod || '';
        const targetUrl = base.replace('/0/', '/' + cardId + '/') +
            (period ? '?period=' + encodeURIComponent(period) : '');
        if (window.SMRouter && window.SMRouter.canHandle(targetUrl)) {
            window.SMRouter.navigate(targetUrl);
        } else {
            window.location.href = targetUrl;
        }
    });

    // ---------- real-time sync ----------

    function refreshLinkedCardSelects() {
        const selects = document.querySelectorAll('select#id_linked_card');
        if (!selects.length) return;
        const cfg = getConfig();
        const url = cfg.urlCreditCardList;
        if (!url) return;
        const period = cfg.selectedPeriod || '';
        const query = period ? '?period=' + encodeURIComponent(period) : '';
        fetch(url + query, { headers: { 'X-Requested-With': 'XMLHttpRequest' } })
            .then(response => response.json())
            .then(data => {
                if (data.status !== 'success') return;
                selects.forEach(function (select) {
                    const current = select.value;
                    select.innerHTML = '';
                    const emptyOption = document.createElement('option');
                    emptyOption.value = '';
                    emptyOption.textContent = '---------';
                    select.appendChild(emptyOption);
                    data.credit_cards.forEach(function (card) {
                        const option = document.createElement('option');
                        option.value = card.id;
                        option.textContent = card.name;
                        select.appendChild(option);
                    });
                    if (current && data.credit_cards.some(function (card) {
                        return String(card.id) === current;
                    })) {
                        select.value = current;
                    }
                });
            })
            .catch(error => console.error('[CreditCards] linked-card refresh failed', error));
    }

    function registerRealtimeHandlers() {
        if (typeof window.wsManager === 'undefined') return;
        _handlersRegistered = true;

        function matchesActiveSilo(data) {
            const cfg = document.getElementById('base-config');
            if (!cfg) return true;
            const active = cfg.dataset.activeCurrency || '';
            if (!active) return true;
            let silo = data ? data.group_currency : undefined;
            if (silo === undefined || silo === null || silo === '') {
                silo = (data && data.flow_group && data.flow_group.currency)
                    ? data.flow_group.currency : (data ? data.currency : undefined);
            }
            if (!silo) silo = cfg.dataset.defaultCurrency || '';
            return silo === active;
        }

        window.wsManager.registerHandler('flowgroup_created', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (!matchesActiveSilo(data)) return;
            if (isCardPayload(data)) {
                scheduleTotalsAndBalanceRefresh(false);
                refreshLinkedCardSelects();
            }
        });

        window.wsManager.registerHandler('flowgroup_updated', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (!data) return;
            if (!matchesActiveSilo(data)) return;
            if (isCardPayload(data)) {
                const row = document.getElementById('credit-card-' + data.id);
                if (row) updateRowFromPayload(row, data);
                scheduleTotalsAndBalanceRefresh(false);
            } else if (data.linked_card_id) {
                scheduleTotalsAndBalanceRefresh(false);
            }
        });

        window.wsManager.registerHandler('flowgroup_deleted', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (data && data.id && removeRow(String(data.id))) {
                refreshDashboardBalance();
            }
        });

        window.wsManager.registerHandler('credit_card_updated', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (!matchesActiveSilo(data)) return;
            if (data && data.credit_card) {
                const row = document.getElementById('credit-card-' + data.credit_card.id);
                if (row) updateRowFromPayload(row, data.credit_card);
                scheduleTotalsAndBalanceRefresh(false);
                refreshLinkedCardSelects();
            }
        });

        window.wsManager.registerHandler('credit_card_deleted', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (data && data.id) {
                if (removeRow(String(data.id))) {
                    refreshDashboardBalance();
                }
                refreshLinkedCardSelects();
            }
        });

        window.wsManager.registerHandler('credit_card_bill_paid', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (!matchesActiveSilo(data)) return;
            if (document.getElementById('credit-cards-body')) {
                scheduleTotalsAndBalanceRefresh(true);
            }
            const cfg = getConfig();
            if (document.getElementById('pay-bill-btn') &&
                data && data.card_cycle &&
                String(data.card_id) === String(cfg.flowGroupId) &&
                (!data.paid_in_period || data.paid_in_period === cfg.selectedPeriod)) {
                updateCardPagePaidUI(data.card_cycle);
            }
        });

        window.wsManager.registerHandler('transaction_created', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (!matchesActiveSilo(data)) return;
            const group = data && data.flow_group ? data.flow_group : null;
            if (!group) return;
            if (group.is_card || group.linked_card_id) {
                scheduleTotalsAndBalanceRefresh(false);
            }
        });

        window.wsManager.registerHandler('transaction_updated', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (!matchesActiveSilo(data)) return;
            const group = data && data.flow_group ? data.flow_group : null;
            if (!group) return;
            if (group.is_card || group.linked_card_id) {
                scheduleTotalsAndBalanceRefresh(false);
            }
        });

        window.wsManager.registerHandler('transaction_deleted', function (payload) {
            const data = payload && payload.data ? payload.data : payload;
            if (data && (data.flow_group_is_card || data.flow_group_linked_card_id ||
                data.is_credit_card)) {
                scheduleTotalsAndBalanceRefresh(false);
            }
        });
    }

    let _handlersRegistered = false;

    function init() {
        if (!document.getElementById('credit-cards-body') &&
            !document.getElementById('id_linked_card') &&
            !document.getElementById('pay-bill-btn')) return;
        initDragAndDrop();
        if (!_handlersRegistered) {
            registerRealtimeHandlers();
        }
    }

    // Re-bind drag-and-drop after partial navigation swaps (SMRouter)
    window.initCreditCardsPage = init;

    if (document.readyState !== 'complete') {
        document.addEventListener('DOMContentLoaded', init);
    }
})();
