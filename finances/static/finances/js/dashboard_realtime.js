/**
 * Real-time Updates for Dashboard
 * Handles WebSocket broadcasts to update the income transactions list
 * Version: 20261224-001 - Use formatDateOnly to prevent date-only off-by-one shifts
 * Previous: 20261202-001 - T17: flowgroup_reordered handled via RealtimeUI (dead listener removed)
 */
(function() {
    'use strict';

    /**
     * Issue #44 (comment 322): keep the credit-card next-bill line of an
     * expense-table row in sync with flowgroup broadcasts. Creates the line
     * for card groups when the payload carries a value, removes it when the
     * split no longer applies (null payload), leaves other groups untouched.
     */
    function updateGroupNextBill(realizedCell, flowgroupData, formatCurrency) {
        if (!flowgroupData.is_credit_card) {
            return;
        }

        const nextTotal = flowgroupData.next_bill_total;
        let billEl = realizedCell.querySelector('.group-next-bill');

        if (nextTotal === null || nextTotal === undefined || nextTotal === '') {
            if (billEl) {
                billEl.remove();
            }
            return;
        }

        if (!billEl) {
            billEl = document.createElement('div');
            billEl.className = 'group-next-bill text-xs font-normal text-gray-500 dark:text-gray-400 mt-1';
            const tbody = document.getElementById('expense-groups-tbody');
            billEl.textContent = (tbody && tbody.dataset.nextBillLabel) || 'Next bill:';
            realizedCell.appendChild(billEl);
        }

        billEl.dataset.value = nextTotal;
        const label = (billEl.textContent.split(':')[0] || 'Next bill') + ':';
        billEl.textContent = label + ' ' + formatCurrency(nextTotal);
    }

    // Local currency formatting function using DASHBOARD_CONFIG
    function formatCurrencyLocal(amount) {
        const config = window.DASHBOARD_CONFIG || {};
        const currencySymbol = config.currencySymbol || '$';
        const thousandSeparator = config.thousandSeparator || ',';
        const decimalSeparator = config.decimalSeparator || '.';

        const num = parseFloat(amount);
        if (isNaN(num)) return currencySymbol + '0' + decimalSeparator + '00';

        // Check if value is negative BEFORE using Math.abs()
        const isNegative = num < 0;

        const parts = Math.abs(num).toFixed(2).split('.');
        const integerPart = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, thousandSeparator);
        // Format as "CA$ -5,00" for negative, "CA$ 5,00" for positive
        return currencySymbol + ' ' + (isNegative ? '-' : '') + integerPart + decimalSeparator + parts[1];
    }

    // Dashboard Real-time Updates Namespace
    window.DashboardRealtime = {
        /**
         * Add new transaction to the list
         */
        addTransaction: function(transactionData, actor) {
            console.log('[Dashboard RT] Adding new transaction:', transactionData);

            // Check if transaction is income type (since dashboard shows income)
            if (!transactionData.is_income) {
                console.log('[Dashboard RT] Transaction is not income, skipping');
                return;
            }

            const tbody = document.getElementById('income-items-body');
            if (!tbody) {
                console.warn('[Dashboard RT] Income tbody not found');
                return;
            }

            // Check if transaction already exists (avoid duplicates)
            const existingRow = document.getElementById(`income-item-${transactionData.id}`);
            if (existingRow) {
                console.log('[Dashboard RT] Transaction already exists, updating instead');
                this.updateTransaction(transactionData, actor);
                return;
            }

            // OWN ACTION CHECK: Skip if this is our own action and template is active (AJAX in progress)
            const currentUserId = document.body.dataset.userId || window.USER_ID || document.getElementById('base-config')?.dataset?.userId;
            const actorId = actor?.id;
            const isOwnAction = actorId && currentUserId && String(actorId) === String(currentUserId);

            console.log('[Dashboard RT] Own action check:', isOwnAction, 'Actor:', actorId, 'Me:', currentUserId);

            if (isOwnAction) {
                // Check if the template row is currently active (being saved)
                const templateRow = document.getElementById('new-income-template');
                const isTemplateActive = templateRow && !templateRow.classList.contains('hidden');

                // Also check if any row is in edit mode
                const rowsInEdit = document.querySelectorAll('tr[data-mode="edit"]');

                if (isTemplateActive || rowsInEdit.length > 0) {
                    console.log('[Dashboard RT] SKIPPING: Own action and local UI is in edit mode (avoiding double entry)');
                    return;
                }
            }

            // Create new row
            const newRow = this._createTransactionRow(transactionData);

            // Insert at the beginning of tbody
            tbody.insertBefore(newRow, tbody.firstChild);

            // CRITICAL FIX: Re-initialize mobile features for the new row
            if (typeof window.initMobileIncomeFeatures === 'function') {
                window.initMobileIncomeFeatures();
                console.log('[Dashboard RT] Mobile features re-initialized for new row');
            }

            // Add fade-in animation
            setTimeout(() => {
                newRow.style.transition = 'background-color 0.5s ease';
                newRow.style.backgroundColor = '';
            }, 100);

            console.log('[Dashboard RT] Transaction added successfully');
        },

        /**
         * Update existing transaction
         */
        updateTransaction: function(transactionData) {
            const row = document.getElementById(`income-item-${transactionData.id}`);
            if (!row) {
                return;
            }

            try {
                // Update description
                const descDisplay = row.querySelector('.cell-description-display');
                if (descDisplay) {
                    descDisplay.textContent = transactionData.description;
                }
                const descInput = row.querySelector('input[data-field="description"]');
                if (descInput) {
                    descInput.value = transactionData.description;
                }

                // Update date
                if (transactionData.date) {
                    const dateDisplay = row.querySelector('.cell-date-display');
                    if (dateDisplay) {
                        dateDisplay.textContent = (typeof formatDateOnly === 'function')
                            ? formatDateOnly(transactionData.date, { day: '2-digit', month: '2-digit' })
                            : String(transactionData.date).slice(0, 10);
                    }
                    const dateInput = row.querySelector('input[data-field="date"]');
                    if (dateInput) {
                        dateInput.value = transactionData.date;
                    }
                    row.dataset.date = transactionData.date;
                }

                // Update amount
                if (transactionData.amount) {
                    const amountDisplay = row.querySelector('.cell-amount-display');
                    if (amountDisplay) {
                        const formattedAmount = formatCurrencyLocal(transactionData.amount);
                        amountDisplay.textContent = formattedAmount;
                    }
                    const amountInput = row.querySelector('input[data-field="amount"]');
                    if (amountInput && typeof formatAmountForInput === 'function') {
                        amountInput.value = formatAmountForInput(transactionData.amount, window.thousandSeparator, window.decimalSeparator);
                    } else if (amountInput) {
                        amountInput.value = transactionData.amount;
                    }
                    // Only use parseLocaleNumber if amount contains comma (locale format)
                    const amountStr = String(transactionData.amount);
                    if (typeof parseLocaleNumber === 'function' && amountStr.includes(',')) {
                        row.dataset.amount = parseLocaleNumber(amountStr, window.thousandSeparator, window.decimalSeparator);
                    } else {
                        row.dataset.amount = transactionData.amount;
                    }
                }

                // Update is_fixed
                if (typeof transactionData.is_fixed !== 'undefined') {
                    row.dataset.isFixed = transactionData.is_fixed ? 'true' : 'false';
                }

                // Update realized status
                if (typeof transactionData.realized !== 'undefined') {
                    row.dataset.realized = transactionData.realized ? 'true' : 'false';

                    // Update row background class
                    if (transactionData.realized) {
                        row.classList.remove('row-not-realized-income');
                        row.classList.add('row-realized-income');
                    } else {
                        row.classList.remove('row-realized-income');
                        row.classList.add('row-not-realized-income');
                    }

                    // Update toggle button
                    const toggleBtn = row.querySelector('.income-realized-toggle');
                    if (toggleBtn) {
                        if (transactionData.realized) {
                            toggleBtn.classList.add('bg-green-500');
                            toggleBtn.classList.remove('bg-gray-300', 'dark:bg-gray-600');
                        } else {
                            toggleBtn.classList.remove('bg-green-500');
                            toggleBtn.classList.add('bg-gray-300', 'dark:bg-gray-600');
                        }

                        const toggleSpan = toggleBtn.querySelector('span');
                        if (toggleSpan) {
                            if (transactionData.realized) {
                                toggleSpan.classList.add('translate-x-4');
                            } else {
                                toggleSpan.classList.remove('translate-x-4');
                            }
                        }
                    }

                    // Update amount cell color (4th column)
                    const amountCell = row.querySelector('td:nth-child(4)');
                    if (amountCell) {
                        if (transactionData.realized) {
                            amountCell.classList.add('text-green-600', 'dark:text-green-500');
                            amountCell.classList.remove('text-gray-400', 'dark:text-gray-500');
                        } else {
                            amountCell.classList.remove('text-green-600', 'dark:text-green-500');
                            amountCell.classList.add('text-gray-400', 'dark:text-gray-500');
                        }
                    }
                }

                // Highlight the updated row to show it changed
                if (window.RealtimeUI && window.RealtimeUI.utils && window.RealtimeUI.utils.highlightElement) {
                    window.RealtimeUI.utils.highlightElement(row, 2000);
                } else {
                    row.style.backgroundColor = 'rgba(250, 204, 21, 0.3)';
                    setTimeout(() => {
                        row.style.backgroundColor = '';
                    }, 2000);
                }

                // Update balance sheet, key metrics, and charts
                // CRITICAL FIX: Add delay to ensure backend has time to recalculate YTD values
                if (typeof updateBalanceSheet === 'function') {
                    setTimeout(() => {
                        updateBalanceSheet();
                    }, 300);
                }
            } catch (error) {
                console.error('[Dashboard RT] Error updating transaction:', error);
            }
        },

        /**
         * Remove transaction from the list
         */
        removeTransaction: function(transactionId) {
            console.log('[Dashboard RT] Removing transaction:', transactionId);

            const row = document.getElementById(`income-item-${transactionId}`);
            if (!row) {
                console.warn('[Dashboard RT] Transaction row not found');
                return;
            }

            // Fade out animation
            row.style.transition = 'opacity 0.3s ease';
            row.style.opacity = '0';

            setTimeout(() => {
                if (row.parentNode) {
                    row.parentNode.removeChild(row);
                    console.log('[Dashboard RT] Transaction removed successfully');
                }
            }, 300);
        },

        /**
         * Create a new transaction row element
         * @private
         */
        _createTransactionRow: function(data) {
            const tr = document.createElement('tr');
            tr.id = `income-item-${data.id}`;
            tr.dataset.itemId = data.id;
            tr.dataset.mode = 'display';
            tr.dataset.realized = data.realized ? 'true' : 'false';
            tr.dataset.isFixed = data.is_fixed ? 'true' : 'false';
            tr.dataset.date = data.date;
            // Only use parseLocaleNumber if amount contains comma (locale format)
            const amountStr = String(data.amount);
            if (typeof parseLocaleNumber === 'function' && amountStr.includes(',')) {
                tr.dataset.amount = parseLocaleNumber(amountStr, window.thousandSeparator, window.decimalSeparator);
            } else {
                tr.dataset.amount = data.amount;
            }
            tr.className = `swipeable-row-income ${data.realized ? 'row-realized-income' : 'row-not-realized-income'} hover:bg-slate-50 dark:hover:bg-gray-700/50`;
            tr.style.backgroundColor = 'rgba(34, 197, 94, 0.1)'; // Initial highlight

            // Format date for display using user's timezone
            let dateDisplay = '';
            if (data.date) {
                dateDisplay = (typeof formatDateOnly === 'function')
                    ? formatDateOnly(data.date, { day: '2-digit', month: '2-digit' })
                    : String(data.date).slice(0, 10);
            }

            // Format amount
            const formattedAmount = formatCurrencyLocal(data.amount);

            // SECURITY FIX (Phase 2 - Enhanced): Use createElement() to avoid innerHTML completely
            // This is the SAFEST approach - no string interpolation, no XSS risk
            const itemId = `income-item-${data.id}`;

            // Helper function to create elements safely
            function createEl(tag, classes, content) {
                const el = document.createElement(tag);
                if (classes) el.className = classes;
                if (content) el.textContent = content;
                return el;
            }

            // TD 1: Drag handle
            const td1 = createEl('td', 'px-2 py-4 text-center drag-handle-cell-income');
            td1.dataset.rowId = itemId;
            const dragIcon = createEl('span', 'material-symbols-outlined text-gray-400 dark:text-gray-500 drag-handle-income cursor-grab active:cursor-grabbing', 'drag_indicator');
            const saveBtn = document.createElement('button');
            saveBtn.type = 'button';
            saveBtn.dataset.action = 'save';
            saveBtn.dataset.itemId = itemId;
            saveBtn.className = 'edit-save-icon-income';
            saveBtn.style.display = 'none';
            saveBtn.appendChild(createEl('span', 'material-symbols-outlined text-green-500 text-2xl', 'check_circle'));
            td1.appendChild(dragIcon);
            td1.appendChild(saveBtn);

            // TD 2: Description
            const td2 = createEl('td', 'py-3 px-3 text-sm text-[#0d171b] dark:text-white');
            const descDisplay = createEl('div', 'cell-description-display truncate');
            descDisplay.textContent = data.description;  // SAFE
            descDisplay.title = data.description;
            const descEdit = createEl('div', 'cell-description-edit hidden');
            const descInput = document.createElement('input');
            descInput.type = 'text';
            descInput.dataset.field = 'description';
            descInput.size = 1;
            descInput.className = 'inline-edit-input inline-edit-input-xs';
            descInput.value = data.description;  // SAFE
            descEdit.appendChild(descInput);
            td2.appendChild(descDisplay);
            td2.appendChild(descEdit);

            // TD 3: Date
            const td3 = createEl('td', 'py-3 px-2 text-xs text-gray-500 dark:text-gray-400 text-center');
            const dateDisplayDiv = createEl('div', 'cell-date-display whitespace-nowrap');
            dateDisplayDiv.textContent = dateDisplay;  // SAFE
            const dateEdit = createEl('div', 'cell-date-edit hidden compact-date-wrap');
            const dateInput = document.createElement('input');
            dateInput.type = 'date';
            dateInput.dataset.field = 'date';
            dateInput.className = 'compact-date-input date-input-field-income';
            dateInput.value = data.date;  // SAFE
            dateInput.setAttribute('data-display-value', dateDisplay);
            dateEdit.appendChild(dateInput);
            td3.appendChild(dateDisplayDiv);
            td3.appendChild(dateEdit);

            // TD 4: Amount + Mobile Actions
            const td4 = createEl('td', `py-3 px-3 text-sm text-right ${data.realized ? 'text-green-600 dark:text-green-500' : 'text-gray-400 dark:text-gray-500'} amount-cell-with-actions`);
            const amountDisplay = createEl('div', 'cell-amount-display whitespace-nowrap');
            amountDisplay.textContent = formattedAmount;  // SAFE
            const amountEdit = createEl('div', 'cell-amount-edit hidden');
            const amountInput = document.createElement('input');
            amountInput.type = 'text';
            amountInput.inputMode = 'decimal';
            amountInput.size = 1;
            amountInput.dataset.field = 'amount';
            amountInput.className = 'inline-edit-input inline-edit-input-xs text-right';
            // Format amount for locale (e.g., 107.18 -> 107,18 in pt-BR)
            amountInput.value = typeof formatAmountForInput === 'function'
                ? formatAmountForInput(data.amount, window.thousandSeparator, window.decimalSeparator)
                : data.amount;
            amountEdit.appendChild(amountInput);

            const mobileActions = createEl('div', 'mobile-actions-btns-income');
            const mobileEditBtn = document.createElement('button');
            mobileEditBtn.type = 'button';
            mobileEditBtn.dataset.action = 'edit';
            mobileEditBtn.dataset.itemId = itemId;
            mobileEditBtn.className = 'mobile-action-btn-income edit-btn-income';
            mobileEditBtn.appendChild(createEl('span', 'material-symbols-outlined', 'edit'));
            const mobileDeleteBtn = document.createElement('button');
            mobileDeleteBtn.type = 'button';
            mobileDeleteBtn.dataset.action = 'delete';
            mobileDeleteBtn.dataset.itemId = itemId;
            mobileDeleteBtn.className = 'mobile-action-btn-income delete-btn-income';
            mobileDeleteBtn.appendChild(createEl('span', 'material-symbols-outlined', 'delete'));
            mobileActions.appendChild(mobileEditBtn);
            mobileActions.appendChild(mobileDeleteBtn);

            td4.appendChild(amountDisplay);
            td4.appendChild(amountEdit);
            td4.appendChild(mobileActions);

            // TD 5: Realized Toggle
            const td5 = createEl('td', 'py-3 px-2 text-center mobile-hide-column');
            const toggleBtn = document.createElement('button');
            toggleBtn.type = 'button';
            toggleBtn.dataset.toggle = 'income-realized';
            toggleBtn.dataset.itemId = itemId;
            toggleBtn.className = `income-realized-toggle relative inline-block w-10 h-6 transition duration-200 ease-in-out rounded-full cursor-pointer ${data.realized ? 'bg-green-500' : 'bg-gray-300 dark:bg-gray-600'}`;
            toggleBtn.appendChild(createEl('span', `absolute left-1 top-1 inline-block w-4 h-4 transition-transform duration-200 ease-in-out transform bg-white rounded-full ${data.realized ? 'translate-x-4' : ''}`));
            td5.appendChild(toggleBtn);

            // TD 6: Desktop Actions
            const td6 = createEl('td', 'px-2 py-3 text-center whitespace-nowrap mobile-hide-column');
            const actionsDisplay = createEl('div', 'actions-display flex justify-center gap-1');
            const editBtn = document.createElement('button');
            editBtn.type = 'button';
            editBtn.dataset.action = 'edit';
            editBtn.dataset.itemId = itemId;
            editBtn.className = 'p-1 text-slate-500 hover:text-primary';
            editBtn.appendChild(createEl('span', 'material-symbols-outlined text-lg', 'edit'));
            const deleteBtn = document.createElement('button');
            deleteBtn.type = 'button';
            deleteBtn.dataset.action = 'delete';
            deleteBtn.dataset.itemId = itemId;
            deleteBtn.className = 'p-1 text-slate-500 hover:text-red-500';
            deleteBtn.appendChild(createEl('span', 'material-symbols-outlined text-lg', 'delete'));
            actionsDisplay.appendChild(editBtn);
            actionsDisplay.appendChild(deleteBtn);

            const actionsEdit = createEl('div', 'actions-edit hidden flex justify-center gap-1');
            const saveBtn2 = document.createElement('button');
            saveBtn2.type = 'button';
            saveBtn2.dataset.action = 'save';
            saveBtn2.dataset.itemId = itemId;
            saveBtn2.className = 'p-1 text-primary hover:text-primary/80';
            saveBtn2.appendChild(createEl('span', 'material-symbols-outlined text-lg', 'check'));
            const cancelBtn = document.createElement('button');
            cancelBtn.type = 'button';
            cancelBtn.dataset.action = 'cancel';
            cancelBtn.dataset.itemId = itemId;
            cancelBtn.className = 'p-1 text-slate-500 hover:text-red-500';
            cancelBtn.appendChild(createEl('span', 'material-symbols-outlined text-lg', 'close'));
            actionsEdit.appendChild(saveBtn2);
            actionsEdit.appendChild(cancelBtn);

            td6.appendChild(actionsDisplay);
            td6.appendChild(actionsEdit);

            // Assemble the row
            tr.appendChild(td1);
            tr.appendChild(td2);
            tr.appendChild(td3);
            tr.appendChild(td4);
            tr.appendChild(td5);
            tr.appendChild(td6);

            return tr;
        },

        /**
         * Add new FlowGroup to the Expense Groups table
         */
        addFlowGroup: function(flowgroupData) {
            console.log('[Dashboard RT] Adding new FlowGroup:', flowgroupData);

            // In per-cycle mode, card containers render in the Credit Cards box
            // (credit_cards.js); in legacy mode they render in Expense Flow Groups.
            const dashCfg = document.getElementById('dashboard-config');
            const cardMode = dashCfg ? (dashCfg.dataset.cardMode || 'cycle') : 'cycle';
            if (cardMode === 'cycle' && flowgroupData.is_credit_card &&
                !flowgroupData.linked_card_id) {
                console.log('[Dashboard RT] Card group handled by the Credit Cards box');
                return;
            }

            const tbody = document.getElementById('expense-groups-tbody');
            if (!tbody) {
                console.warn('[Dashboard RT] Expense groups tbody not found');
                return;
            }

            // Check if FlowGroup already exists (avoid duplicates)
            const existingRow = tbody.querySelector(`tr[data-group-id="${flowgroupData.id}"]`);
            if (existingRow) {
                console.log('[Dashboard RT] FlowGroup already exists, updating instead');
                this.updateFlowGroup(flowgroupData);
                return;
            }

            // Create new row (simplified version - real implementation would match template exactly)
            const newRow = document.createElement('tr');
            newRow.dataset.groupId = flowgroupData.id;
            newRow.dataset.order = flowgroupData.order || 0;
            newRow.dataset.accessible = 'true';
            newRow.className = 'draggable-row cursor-default hover:bg-gray-50 dark:hover:bg-gray-700/30 group-row-clickable';
            newRow.draggable = true;

            const urlParams = new URLSearchParams(window.location.search);
            const currentPeriod = urlParams.get('period');
            let groupUrl = `/flow-group/${flowgroupData.id}/edit/`;
            if (currentPeriod) {
                groupUrl += `?period=${encodeURIComponent(currentPeriod)}`;
            }
            newRow.dataset.groupUrl = groupUrl;

            // Child group styling
            if (flowgroupData.is_kids_group) {
                newRow.style.color = '#DAA520';
            }

            const estimatedFormatted = formatCurrencyLocal(flowgroupData.budgeted_amount || '0.00');
            const realizedFormatted = formatCurrencyLocal('0.00');

            // SECURITY FIX (Phase 2 - Enhanced): Use createElement() to avoid innerHTML completely
            // No string interpolation = No XSS risk

            // Helper function (same as above)
            function createEl(tag, classes, content) {
                const el = document.createElement(tag);
                if (classes) el.className = classes;
                if (content) el.textContent = content;
                return el;
            }

            // TD 1: Drag handle
            const td1 = createEl('td', 'px-2 py-4 text-center drag-handle-cell');
            td1.appendChild(createEl('span', 'material-symbols-outlined text-gray-400 dark:text-gray-500 drag-handle cursor-grab active:cursor-grabbing', 'drag_indicator'));

            // TD 2: FlowGroup Name
            const td2 = createEl('td', 'py-4 px-4 text-sm text-[#0d171b] dark:text-white');
            const flexCol = createEl('div', 'flex flex-col gap-1');
            const flexRow = createEl('div', 'flex items-center gap-2');
            const nameSpan = createEl('span');
            nameSpan.textContent = flowgroupData.name;  // SAFE - prevents XSS
            flexRow.appendChild(nameSpan);
            flexCol.appendChild(flexRow);
            td2.appendChild(flexCol);

            // TD 3: Estimated Amount
            const td3 = createEl('td', 'py-4 px-4 text-sm text-gray-500 dark:text-gray-400 text-right group-estimated');
            td3.dataset.value = '0.00';
            const estimatedSpan = createEl('span');
            estimatedSpan.textContent = estimatedFormatted;  // SAFE
            td3.appendChild(estimatedSpan);

            // TD 4: Realized Amount
            const td4 = createEl('td', 'py-4 px-4 text-sm text-red-600 dark:text-red-500 text-right group-realized');
            td4.dataset.value = '0.00';
            const realizedSpan = createEl('span');
            realizedSpan.textContent = realizedFormatted;  // SAFE
            td4.appendChild(realizedSpan);

            // Assemble the row
            newRow.appendChild(td1);
            newRow.appendChild(td2);
            newRow.appendChild(td3);
            newRow.appendChild(td4);

            // ATTACH CLICK HANDLER IMMEDIATELY (since dashboard.js uses direct attachment not delegation)
            newRow.addEventListener('click', function(e) {
                // Don't navigate if clicking on drag handle
                if (e.target.closest('.drag-handle-cell') || e.target.closest('.drag-handle')) {
                    return;
                }

                const url = this.getAttribute('data-group-url');
                if (url) {
                    window.location.href = url;
                }
            });

            // Add cursor pointer on hover
            newRow.addEventListener('mouseover', function(e) {
                if (!e.target.closest('.drag-handle-cell') && !e.target.closest('.drag-handle')) {
                    this.style.cursor = 'pointer';
                }
            });

            // Insert at the end (before "empty" message row if exists)
            const emptyRow = tbody.querySelector('tr td[colspan]');
            if (emptyRow) {
                emptyRow.parentElement.remove();
            }
            tbody.appendChild(newRow);

            // Add highlight animation
            if (window.RealtimeUI && window.RealtimeUI.utils && window.RealtimeUI.utils.highlightElement) {
                window.RealtimeUI.utils.highlightElement(newRow, 2000);
            }

            // Update balance sheet
            if (typeof updateBalanceSheet === 'function') {
                updateBalanceSheet();
            }

            // Update pie chart
            if (typeof updatePieChart === 'function') {
                updatePieChart();
            }

            console.log('[Dashboard RT] FlowGroup added successfully and click handler attached');
        },

        /**
         * Update existing FlowGroup in the Expense Groups table
         */
        updateFlowGroup: function(flowgroupData) {
            console.log('[Dashboard RT] Updating FlowGroup:', flowgroupData);

            const row = document.querySelector(`tr[data-group-id="${flowgroupData.id}"]`);
            if (!row) {
                console.log('[Dashboard RT] FlowGroup row not found in current view (may be in different period or no access)');
                return;
            }

            try {
                // DETERMINE ACCESSIBILITY for current user based on broadcast data
                const memberRole = window.DASHBOARD_CONFIG?.memberRole || null;
                const currentUserId = parseInt(document.getElementById('base-config')?.dataset?.userId || window.USER_ID || '0');
                const assignedMembers = (flowgroupData.assigned_members || []).map(id => parseInt(id));
                const assignedChildren = (flowgroupData.assigned_children || []).map(id => parseInt(id));
                const isShared = flowgroupData.is_shared || false;
                const isKidsGroup = flowgroupData.is_kids_group || false;
                const ownerId = flowgroupData.owner_id ? parseInt(flowgroupData.owner_id) : null;

                let isAccessible = false;

                // Same logic as backend can_access_flow_group()
                if (ownerId && currentUserId === ownerId) {
                    isAccessible = true;
                } else if (memberRole === 'ADMIN') {
                    isAccessible = true;
                } else if (memberRole === 'PARENT') {
                    if (isShared && assignedMembers.includes(currentUserId)) {
                        isAccessible = true;
                    } else if (isKidsGroup) {
                        isAccessible = true;
                    }
                } else if (memberRole === 'CHILD') {
                    if (isKidsGroup && assignedChildren.includes(currentUserId)) {
                        isAccessible = true;
                    }
                }

                console.log('[Dashboard RT] Accessibility check:', {
                    memberRole,
                    currentUserId,
                    ownerId,
                    assignedMembers,
                    assignedChildren,
                    isShared,
                    isKidsGroup,
                    isAccessible
                });

                // UPDATE ACCESSIBILITY VISUAL STATE
                const currentAccessible = row.dataset.accessible === 'true';

                if (isAccessible !== currentAccessible) {
                    console.log('[Dashboard RT] Accessibility changed, updating UI:', { from: currentAccessible, to: isAccessible });

                    // Update data-accessible attribute
                    row.dataset.accessible = isAccessible ? 'true' : 'false';

                    // Update opacity-50 class on row
                    if (isAccessible) {
                        row.classList.remove('opacity-50');
                        row.classList.add('group-row-clickable');
                    } else {
                        row.classList.add('opacity-50');
                        row.classList.remove('group-row-clickable');
                    }

                    // Update or remove "No Access" badge
                    const nameBadgeContainer = row.querySelector('td:nth-child(2) .flex.items-center.gap-2');
                    if (nameBadgeContainer) {
                        let noAccessBadge = nameBadgeContainer.querySelector('.bg-gray-200.dark\\:bg-gray-700');
                        if (!isAccessible && !noAccessBadge) {
                            // Add "No Access" badge
                            const badge = document.createElement('span');
                            badge.className = 'text-xs bg-gray-200 dark:bg-gray-700 text-gray-600 dark:text-gray-400 px-2 py-1 rounded-full mobile-hide-badge';
                            badge.textContent = window.DASHBOARD_CONFIG?.i18n?.noAccess || 'No Access';
                            nameBadgeContainer.appendChild(badge);
                        } else if (isAccessible && noAccessBadge) {
                            // Remove "No Access" badge
                            noAccessBadge.remove();
                        }
                    }

                    // Update name cell text color
                    const nameCellText = row.querySelector('td:nth-child(2)');
                    if (nameCellText) {
                        if (isAccessible) {
                            nameCellText.classList.remove('text-gray-400', 'dark:text-gray-500');
                            nameCellText.classList.add('text-[#0d171b]', 'dark:text-white');
                        } else {
                            nameCellText.classList.remove('text-[#0d171b]', 'dark:text-white');
                            nameCellText.classList.add('text-gray-400', 'dark:text-gray-500');
                        }
                    }

                    // ATTACH OR REMOVE CLICK HANDLER based on accessibility
                    if (isAccessible) {
                        // Attach click handler if not already attached
                        if (!row.dataset.clickHandlerAttached) {
                            // Create named handler function so we can remove it later if needed
                            const clickHandler = function(e) {
                                // Don't navigate if clicking on drag handle
                                if (e.target.closest('.drag-handle-cell') || e.target.closest('.drag-handle')) {
                                    return;
                                }

                                const url = row.getAttribute('data-group-url');
                                if (url) {
                                    window.location.href = url;
                                }
                            };

                            const hoverHandler = function(e) {
                                if (!e.target.closest('.drag-handle-cell') && !e.target.closest('.drag-handle')) {
                                    row.style.cursor = 'pointer';
                                }
                            };

                            row.addEventListener('click', clickHandler);
                            row.addEventListener('mouseover', hoverHandler);

                            // Store reference to handlers for later removal
                            row._flowGroupClickHandler = clickHandler;
                            row._flowGroupHoverHandler = hoverHandler;
                            row.dataset.clickHandlerAttached = 'true';
                            console.log('[Dashboard RT] Click handler attached to FlowGroup:', flowgroupData.id);
                        }
                    } else {
                        // Remove click handler if attached
                        if (row._flowGroupClickHandler) {
                            row.removeEventListener('click', row._flowGroupClickHandler);
                            row.removeEventListener('mouseover', row._flowGroupHoverHandler);
                            delete row._flowGroupClickHandler;
                            delete row._flowGroupHoverHandler;
                            delete row.dataset.clickHandlerAttached;
                            console.log('[Dashboard RT] Click handler removed from FlowGroup:', flowgroupData.id);
                        }
                    }
                }

                // Update name (2nd column)
                const nameSpan = row.querySelector('td:nth-child(2) .flex.items-center.gap-2 > span:first-child');
                if (nameSpan) {
                    nameSpan.textContent = flowgroupData.name;
                }

                // Sync the linked-card indicator next to the group name
                const cardNameContainer = row.querySelector('td:nth-child(2) .flex.flex-col');
                let cardIndicator = cardNameContainer
                    ? cardNameContainer.querySelector('[data-linked-card-name]')?.closest('div')
                    : null;
                if (flowgroupData.linked_card_id && cardNameContainer) {
                    if (!cardIndicator) {
                        cardIndicator = document.createElement('div');
                        cardIndicator.className = 'text-xs text-purple-600 dark:text-purple-400 font-medium flex items-center gap-1';
                        cardIndicator.innerHTML = '<span class="material-symbols-outlined text-sm">credit_card</span>';
                        const arrowSpan = document.createElement('span');
                        arrowSpan.setAttribute('data-linked-card-name', '');
                        cardIndicator.appendChild(arrowSpan);
                        const nameRow = cardNameContainer.querySelector('.flex.items-center.gap-2');
                        if (nameRow) {
                            nameRow.insertAdjacentElement('afterend', cardIndicator);
                        } else {
                            cardNameContainer.appendChild(cardIndicator);
                        }
                    }
                    const indicatorSpan = cardIndicator.querySelector('[data-linked-card-name]');
                    if (indicatorSpan) {
                        indicatorSpan.textContent = '\u2192 ' + (flowgroupData.linked_card_name || '');
                    }
                } else if (cardIndicator) {
                    cardIndicator.remove();
                }

                // Use budget_warning from backend - NO frontend calculation!
                const hasBudgetWarning = flowgroupData.budget_warning || false;

                // Update estimated (3rd column) with budget warning logic
                const estimatedCell = row.querySelector('.group-estimated');
                if (estimatedCell) {
                    // Show budgeted_amount normally, or total_estimated if over budget
                    const displayValue = hasBudgetWarning ? flowgroupData.total_estimated : flowgroupData.budgeted_amount;
                    const formattedEstimated = formatCurrencyLocal(displayValue || '0.00');
                    estimatedCell.textContent = formattedEstimated;
                    estimatedCell.dataset.value = displayValue || '0.00';

                    // Update CSS classes considering accessibility
                    // Priority: child_group > budget_warning > not_accessible > default
                    estimatedCell.classList.remove('text-gray-500', 'dark:text-gray-400', 'text-yellow-600', 'dark:text-yellow-500', 'font-semibold', 'text-gray-400', 'dark:text-gray-500', 'font-medium');

                    if (flowgroupData.is_kids_group) {
                        estimatedCell.classList.add('font-medium');
                    } else if (hasBudgetWarning) {
                        estimatedCell.classList.add('text-yellow-600', 'dark:text-yellow-500', 'font-semibold');
                    } else if (!isAccessible) {
                        estimatedCell.classList.add('text-gray-400', 'dark:text-gray-500');
                    } else {
                        estimatedCell.classList.add('text-gray-500', 'dark:text-gray-400');
                    }
                }

                // Update or add budget warning message
                const nameContainer = row.querySelector('td:nth-child(2) .flex.flex-col');
                if (nameContainer) {
                    // Remove existing warning if present
                    const existingWarning = nameContainer.querySelector('.overbudget-warning, .text-xs.text-yellow-600');
                    if (existingWarning) {
                        existingWarning.remove();
                    }

                    // Add warning if backend says over budget
                    if (hasBudgetWarning) {
                        const warningDiv = document.createElement('div');
                        warningDiv.className = 'overbudget-warning text-xs text-yellow-600 dark:text-yellow-400 font-medium';

                        // Get i18n text with safety checks
                        let warningText = '⚠ Over budget';
                        if (window.DASHBOARD_CONFIG && window.DASHBOARD_CONFIG.i18n && window.DASHBOARD_CONFIG.i18n.overBudget) {
                            warningText = window.DASHBOARD_CONFIG.i18n.overBudget;
                        }
                        warningDiv.textContent = warningText;

                        nameContainer.appendChild(warningDiv);
                        console.log('[Dashboard RT] Overbudget warning added for group:', flowgroupData.id);
                    } else {
                        console.log('[Dashboard RT] No overbudget warning for group:', flowgroupData.id);
                    }
                }

                // Update realized (4th column)
                // Issue #44 (comment 322): write into the .group-realized-value
                // span so the sibling next-bill line survives the update.
                const realizedCell = row.querySelector('.group-realized');
                if (realizedCell) {
                    const formattedRealized = formatCurrencyLocal(flowgroupData.total_realized || '0.00');
                    // Credit-card groups render the pending marker next to the amount
                    const cardPendingSuffix = (flowgroupData.is_credit_card && !flowgroupData.closed) ? ' *' : '';
                    const realizedValueEl = realizedCell.querySelector('.group-realized-value') || realizedCell;
                    realizedValueEl.textContent = formattedRealized + cardPendingSuffix;
                    realizedCell.dataset.value = flowgroupData.total_realized || '0.00';

                    // Update CSS classes considering accessibility
                    // Priority: child_group > credit_card_pending > not_accessible > default
                    realizedCell.classList.remove('text-red-600', 'dark:text-red-500', 'text-orange-600', 'dark:text-orange-500', 'font-semibold', 'text-gray-400', 'dark:text-gray-500', 'font-medium');
                    realizedValueEl.classList.remove('text-red-600', 'dark:text-red-500', 'text-orange-600', 'dark:text-orange-500', 'font-semibold', 'text-gray-400', 'dark:text-gray-500', 'font-medium');

                    if (flowgroupData.is_kids_group) {
                        realizedCell.classList.add('font-medium');
                        realizedValueEl.classList.add('font-medium');
                    } else if (flowgroupData.is_credit_card && !flowgroupData.closed) {
                        realizedCell.classList.add('text-orange-600', 'dark:text-orange-500', 'font-semibold');
                        realizedValueEl.classList.add('text-orange-600', 'dark:text-orange-500', 'font-semibold');
                    } else if (!isAccessible) {
                        realizedCell.classList.add('text-gray-400', 'dark:text-gray-500');
                        realizedValueEl.classList.add('text-gray-400', 'dark:text-gray-500');
                    } else {
                        realizedCell.classList.add('text-red-600', 'dark:text-red-500');
                        realizedValueEl.classList.add('text-red-600', 'dark:text-red-500');
                    }

                    // Issue #44 (comment 322): keep the next-bill split in sync
                    updateGroupNextBill(realizedCell, flowgroupData, formatCurrencyLocal);
                }

                // Highlight the updated row
                if (window.RealtimeUI && window.RealtimeUI.utils && window.RealtimeUI.utils.highlightElement) {
                    window.RealtimeUI.utils.highlightElement(row, 2000);
                }

                // Update balance sheet
                if (typeof updateBalanceSheet === 'function') {
                    updateBalanceSheet();
                }

                // Update pie chart
                if (typeof updatePieChart === 'function') {
                    updatePieChart();
                }
            } catch (error) {
                console.error('[Dashboard RT] Error updating FlowGroup:', error);
            }
        },

        /**
         * Remove FlowGroup from the Expense Groups table
         */
        removeFlowGroup: function(flowgroupId) {
            console.log('[Dashboard RT] Removing FlowGroup:', flowgroupId);

            const row = document.querySelector(`tr[data-group-id="${flowgroupId}"]`);
            if (!row) {
                console.warn('[Dashboard RT] FlowGroup row not found');
                return;
            }

            // Fade out animation
            row.style.transition = 'opacity 0.3s ease';
            row.style.opacity = '0';

            setTimeout(() => {
                if (row.parentNode) {
                    row.parentNode.removeChild(row);

                    // Check if table is now empty, add "No groups" message
                    const tbody = document.getElementById('expense-groups-tbody');
                    if (tbody && tbody.children.length === 0) {
                        const emptyRow = document.createElement('tr');
                        const emptyCell = document.createElement('td');
                        emptyCell.setAttribute('colspan', '4');
                        emptyCell.className = 'py-4 px-4 text-center text-gray-500';
                        emptyCell.textContent = window.DASHBOARD_CONFIG?.i18n?.noExpenseGroups || 'No expense groups defined.';
                        emptyRow.appendChild(emptyCell);
                        tbody.appendChild(emptyRow);
                    }

                    // Update balance sheet
                    if (typeof updateBalanceSheet === 'function') {
                        updateBalanceSheet();
                    }

                    // Update pie chart
                    if (typeof updatePieChart === 'function') {
                        updatePieChart();
                    }

                    console.log('[Dashboard RT] FlowGroup removed successfully');
                }
            }, 300);
        },

        /**
         * Reorder FlowGroups in the table
         */
        reorderFlowGroups: function(groupsData) {
            console.log('[Dashboard RT] Reordering FlowGroups:', groupsData);

            const tbody = document.getElementById('expense-groups-tbody');
            if (!tbody) {
                console.warn('[Dashboard RT] Expense groups tbody not found');
                return;
            }

            // Create a map of group_id -> order
            const orderMap = {};
            groupsData.forEach(function(group) {
                orderMap[group.id] = group.order;
            });

            // Update data-order attributes
            const rows = Array.from(tbody.querySelectorAll('tr[data-group-id]'));
            rows.forEach(function(row) {
                const groupId = row.dataset.groupId;
                if (orderMap[groupId]) {
                    row.dataset.order = orderMap[groupId];
                }
            });

            // Sort rows by order
            rows.sort(function(a, b) {
                const orderA = parseInt(a.dataset.order) || 0;
                const orderB = parseInt(b.dataset.order) || 0;
                return orderA - orderB;
            });

            // Re-append rows in new order
            rows.forEach(function(row) {
                tbody.appendChild(row);
            });

            console.log('[Dashboard RT] FlowGroups reordered successfully');
        },

        /**
         * v1.8.1 (T18): Re-sort the income widget rows after a remote (or
         * own) reorder broadcast. data: {currency, items: [{id, order}]}.
         * Idempotent: rows already in the target order stay put, and the
         * re-append is what syncs the DOM order for everyone.
         */
        reorderIncomeItems: function(data, actor) {
            console.log('[Dashboard RT] Reordering income items:', data);

            if (!data || !Array.isArray(data.items) || data.items.length === 0) {
                console.warn('[Dashboard RT] Reorder payload missing items, skipping');
                return;
            }

            const tbody = document.getElementById('income-items-body');
            if (!tbody) {
                console.warn('[Dashboard RT] Income tbody not found');
                return;
            }

            // Keep payload order as the sequence; rows not in the payload
            // keep their relative order after the reordered ones.
            const rowById = {};
            const touched = new Set();
            data.items.forEach(function(item, index) {
                const row = document.getElementById(`income-item-${item.id}`);
                if (row) {
                    row.dataset.order = index + 1;
                    rowById[String(item.id)] = row;
                    touched.add(row);
                }
            });

            // Re-append payload rows first (in order), then the remaining rows
            data.items.forEach(function(item) {
                const row = rowById[String(item.id)];
                if (row) tbody.appendChild(row);
            });
            Array.from(tbody.querySelectorAll('tr[id^="income-item-"]')).forEach(function(row) {
                if (!touched.has(row)) {
                    tbody.appendChild(row);
                }
            });

            console.log('[Dashboard RT] Income items reordered successfully');
        }
    };

    // Listen for Transaction creation events (income)
    document.addEventListener('realtime:transaction:created', function(event) {
        if (!document.getElementById('dashboard-config')) return;
        console.log('[Dashboard RT] Received transaction:created event:', event.detail);
        if (window.DashboardRealtime && window.DashboardRealtime.addTransaction) {
            window.DashboardRealtime.addTransaction(event.detail.data, event.detail.actor);
        }
    });

    // Listen for Transaction update events (income)
    document.addEventListener('realtime:transaction:updated', function(event) {
        if (!document.getElementById('dashboard-config')) return;
        console.log('[Dashboard RT] Received transaction:updated event:', event.detail);
        if (window.DashboardRealtime && window.DashboardRealtime.updateTransaction) {
            window.DashboardRealtime.updateTransaction(event.detail.data);
        }
    });

    // Listen for Transaction deletion events (income)
    document.addEventListener('realtime:transaction:deleted', function(event) {
        if (!document.getElementById('dashboard-config')) return;
        console.log('[Dashboard RT] Received transaction:deleted event:', event.detail);
        if (window.DashboardRealtime && window.DashboardRealtime.removeTransaction) {
            const transactionId = event.detail.data.id || event.detail.data.transaction_id;
            window.DashboardRealtime.removeTransaction(transactionId);
        }
    });

    // Listen for FlowGroup creation events
    document.addEventListener('realtime:flowgroup:created', function(event) {
        if (!document.getElementById('dashboard-config')) return;
        console.log('[Dashboard RT] Received flowgroup:created event:', event.detail);
        if (window.DashboardRealtime && window.DashboardRealtime.addFlowGroup) {
            window.DashboardRealtime.addFlowGroup(event.detail.data);
        }
    });

    // Listen for FlowGroup update events
    document.addEventListener('realtime:flowgroup:updated', function(event) {
        if (!document.getElementById('dashboard-config')) return;
        console.log('[Dashboard RT] Received flowgroup:updated event:', event.detail);
        if (window.DashboardRealtime && window.DashboardRealtime.updateFlowGroup) {
            window.DashboardRealtime.updateFlowGroup(event.detail.data);
        }
    });

    // Listen for FlowGroup deletion events
    document.addEventListener('realtime:flowgroup:deleted', function(event) {
        if (!document.getElementById('dashboard-config')) return;
        console.log('[Dashboard RT] Received flowgroup:deleted event:', event.detail);
        if (window.DashboardRealtime && window.DashboardRealtime.removeFlowGroup) {
            const flowgroupId = event.detail.data.id || event.detail.data.flowgroup_id;
            window.DashboardRealtime.removeFlowGroup(flowgroupId);
        }
    });

    // v1.8.1 (T18): listen for income item reorder events
    document.addEventListener('realtime:income:items:reordered', function(event) {
        if (!document.getElementById('dashboard-config')) return;
        console.log('[Dashboard RT] Received income:items:reordered event:', event.detail);
        if (window.DashboardRealtime && window.DashboardRealtime.reorderIncomeItems) {
            window.DashboardRealtime.reorderIncomeItems(event.detail.data, event.detail.actor);
        }
    });

    // NOTE (v1.8.1 T17): FlowGroup reorder broadcasts are handled through
    // RealtimeUI.handleFlowGroupReordered, which calls
    // DashboardRealtime.reorderFlowGroups(groupsData) directly. There is
    // deliberately no 'realtime:flowgroups:reordered' DOM listener here:
    // RealtimeUI triggers 'realtime:flowgroup:reordered' (singular) and a
    // duplicate listener would apply the same reorder twice.

    console.log('[Dashboard RT] Real-time updates initialized');
})();
