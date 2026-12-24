/**
 * FlowGroup_realtime.js - Real-time Updates for FlowGroup Page
 * PHASE 3 CSP Compliance: All inline real-time scripts moved to external file
 * Version: 20261224-003 - Escape description and member name in realtime row HTML (XSS hardening)
 * Previous: 20261224-001 - Use formatDateOnlyShort to prevent date-only off-by-one shifts
 * Previous: 20261209-006 - Style next-bill card items in gold without inline badge
 * Previous: 20261202-001 - T18: reorder items on flowgroup_items_reordered broadcasts
 * Previous: 20261105-001 - card view keeps the linked-card dropdown hidden on remote updates
 * Previous: 20260615-001 - Keep stored date verbatim for date-full/input (fix timezone date rebuild bug)
 * Handles WebSocket broadcasts to update the page when other users make changes
 */

(function() {
    'use strict';

    // FlowGroup Real-time Updates Namespace
    window.FlowGroupRealtime = {
        /**
         * Add new transaction to the list
         */
        addTransaction: function(transactionData, actor) {
            console.log('[FlowGroup RT] Adding new transaction:', transactionData);

            // Get current FlowGroup ID from multiple sources
            const currentFlowGroupId = 
                document.getElementById('flow-group-form')?.getAttribute('data-flow-group-id') || 
                window.FLOWGROUP_CONFIG?.flowGroupId ||
                document.getElementById('base-config')?.dataset?.flowGroupId;

            // Robust extraction of target FlowGroup ID from backend broadcast
            let transactionFlowGroupId = transactionData.flow_group_id || transactionData.flowgroup_id;
            if (!transactionFlowGroupId && transactionData.flow_group) {
                if (typeof transactionData.flow_group === 'object') {
                    transactionFlowGroupId = transactionData.flow_group.id;
                } else {
                    transactionFlowGroupId = transactionData.flow_group;
                }
            }
            
            console.log('[FlowGroup RT] ID Check -> Transaction FG:', transactionFlowGroupId, 'Current Page FG:', currentFlowGroupId);

            if (!currentFlowGroupId || !transactionFlowGroupId || String(transactionFlowGroupId) !== String(currentFlowGroupId)) {
                console.log('[FlowGroup RT] SKIPPING: Transaction not for this FlowGroup');
                return;
            }

            const transactionId = transactionData.id || transactionData.transaction_id;
            if (!transactionId) {
                console.error('[FlowGroup RT] ERROR: Transaction ID missing in broadcast data!', transactionData);
                return;
            }

            const tbody = document.getElementById('expense-items-body');
            if (!tbody) {
                console.warn('[FlowGroup RT] Items tbody not found (#expense-items-body)');
                return;
            }

            // Check if transaction already exists (avoid duplicates)
            const existingRow = document.getElementById(`item-${transactionId}`);
            if (existingRow) {
                console.log('[FlowGroup RT] Transaction already exists, updating instead');
                this.updateTransaction(transactionData, actor);
                return;
            }

            // OWN ACTION CHECK: Only skip if this is our own action and we are already handling it via AJAX
            const currentUserId = document.body.dataset.userId || window.USER_ID || document.getElementById('base-config')?.dataset?.userId;
            const actorId = actor?.id;
            
            const isOwnAction = actorId && currentUserId && String(actorId) === String(currentUserId);
            console.log('[FlowGroup RT] Own action check:', isOwnAction, 'Actor:', actorId, 'Me:', currentUserId);

            if (isOwnAction) {
                // Check if the template row is currently being submitted (AJAX in progress)
                // If it is, we skip adding via WebSocket to avoid double entries
                const templateRow = document.getElementById('new-item-template');
                const isTemplateActive = templateRow && !templateRow.classList.contains('hidden');
                
                // Also check if any other row is in edit mode and might be the current action
                const rowsInEdit = document.querySelectorAll('tr[data-mode="edit"]');
                
                if (isTemplateActive || rowsInEdit.length > 0) {
                    console.log('[FlowGroup RT] SKIPPING: Own action and local UI is in edit mode (avoiding double entry)');
                    return;
                }
            }

            console.log('[FlowGroup RT] PROCEEDING with row creation for ID:', transactionId);

            // Create new row dynamically (no reload!)
            try {
                console.log('[FlowGroup RT] Calling createTransactionRow...');
                const newRow = this.createTransactionRow(transactionData);
                if (newRow) {
                    const templateRow = document.getElementById('new-item-template');
                    if (templateRow) {
                        console.log('[FlowGroup RT] Inserting row before #new-item-template');
                        tbody.insertBefore(newRow, templateRow);
                    } else {
                        const totalsRow = document.getElementById('totals-row');
                        if (totalsRow) {
                            console.log('[FlowGroup RT] Inserting row before #totals-row');
                            tbody.insertBefore(newRow, totalsRow);
                        } else {
                            console.log('[FlowGroup RT] Appending row to end of tbody');
                            tbody.appendChild(newRow);
                        }
                    }
                    console.log('[FlowGroup RT] Row inserted successfully into DOM');

                    // Remove empty state if present
                    const emptyStateRow = document.getElementById('empty-state-row');
                    if (emptyStateRow) {
                        emptyStateRow.style.display = 'none';
                    }

                    // Highlight the new row
                    if (window.RealtimeUI?.utils?.highlightElement) {
                        window.RealtimeUI.utils.highlightElement(newRow, 2000);
                    }

                    // Re-apply bill lock state if viewing a locked bill outside Edit Bill mode
                    if (window.FLOWGROUP_CONFIG?.isBillLocked &&
                        !window.FLOWGROUP_CONFIG?.isEditingClosedBill &&
                        typeof window.blockAllFields === 'function') {
                        window.blockAllFields(true);
                    }

                    // Update summary locally after addition
                    if (typeof window.updateSummary === 'function') {
                        window.updateSummary();
                    }
                    if (typeof window.updateBudgetWarning === 'function') {
                        window.updateBudgetWarning();
                    }
                } else {
                    console.error('[FlowGroup RT] Failed to create new transaction row');
                }
            } catch (err) {
                console.error('[FlowGroup RT] Error during row insertion:', err);
            }
        },

        /**
         * Create a new transaction row element matching FlowGroup.html exactly
         */
        createTransactionRow: function(data) {
            const closing = window.FLOWGROUP_CONFIG?.cardClosingDate || '';
            const isNextBill = !!(window.FLOWGROUP_CONFIG?.isCardView && closing && data.date > closing);
            const billBucket = isNextBill ? 'next' : 'current';
            const tr = document.createElement('tr');
            tr.id = `item-${data.id}`;
            tr.setAttribute('data-item-id', data.id);
            tr.setAttribute('data-mode', 'display');
            tr.setAttribute('data-realized', data.realized ? 'true' : 'false');
            tr.setAttribute('data-fixed', data.is_fixed ? 'true' : 'false');
            tr.setAttribute('data-bill-bucket', billBucket);
            tr.setAttribute('data-amount', data.amount);
            tr.setAttribute('draggable', 'true');
            if (isNextBill) {
                tr.setAttribute('title', window.FLOWGROUP_CONFIG?.i18n?.nextBill || 'Next bill');
            }
            tr.className = `draggable-row swipeable-row ${isNextBill ? 'next-bill-expense-row ' : ''}${data.realized ? 'row-realized' : 'row-not-realized'} ${data.is_fixed ? 'row-fixed' : ''} hover:bg-slate-50 dark:hover:bg-gray-700/50`;

            const currencySymbol = window.FLOWGROUP_CONFIG?.currencySymbol || '$';
            const thousandSeparator = window.FLOWGROUP_CONFIG?.thousandSeparator || '.';
            const decimalSeparator = window.FLOWGROUP_CONFIG?.decimalSeparator || ',';
            const isChild = window.FLOWGROUP_CONFIG?.memberRoleForPeriod === 'CHILD';

            // .date-full and <input type="date"> must use the stored date verbatim
            // (YYYY-MM-DD). Only the short label (dd/mm) is localized to the user's
            // timezone. Mixing getFullYear() with tz-converted day/month produced
            // inconsistent dates that corrupted the value on edit/save.
            const formattedDate = data.date;
            const shortDate = (typeof formatDateOnlyShort === 'function')
                ? formatDateOnlyShort(data.date)
                : String(data.date).slice(0, 10);

            // Format amount - explicitly use FLOWGROUP_CONFIG like dashboard.js does
            const amountValue = parseFloat(data.amount || 0);
            const formattedAmount = typeof window.formatCurrency === 'function'
                ? window.formatCurrency(amountValue, currencySymbol, thousandSeparator, decimalSeparator)
                : amountValue.toFixed(2);
            
            const rawAmount = typeof window.formatAmountForInput === 'function'
                ? window.formatAmountForInput(amountValue, thousandSeparator, decimalSeparator)
                : amountValue.toFixed(2).replace('.', decimalSeparator);
            
            // Robust member extraction
            let memberName = '-';
            let memberId = '';
            
            if (data.member_name) {
                memberName = data.member_name;
            } else if (data.member) {
                if (typeof data.member === 'object') {
                    memberName = data.member.username || data.member.name || '-';
                } else {
                    memberName = data.member;
                }
            }
            
            memberId = data.member_id || (data.member && typeof data.member === 'object' ? data.member.id : '');

            const escHtml = (v) => String(v == null ? '' : v)
                .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
            const safeDescription = escHtml(data.description);
            const safeMemberName = escHtml(memberName);
            const safeMemberId = escHtml(memberId);

            // Row Inner HTML (8 columns total - consolidating display/edit in same TD)
            tr.innerHTML = `
                <td class="px-2 py-4 text-center drag-handle-cell" data-row-id="item-${data.id}">
                    ${!isChild ? `
                    <div class="mobile-fixed-btn-container">
                        <button type="button" data-action="toggle-transaction-fixed" data-row-id="item-${data.id}"
                                class="mobile-fixed-btn ${data.is_fixed ? 'active' : ''}" title="Mark as recurring expense">
                            <svg class="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.5" d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8m0-5v5h5" />
                            </svg>
                        </button>
                    </div>` : ''}
                    <span class="material-symbols-outlined text-gray-400 dark:text-gray-500 drag-handle cursor-grab active:cursor-grabbing">drag_indicator</span>
                    <button type="button" data-action="save" data-row-id="item-${data.id}" class="edit-save-icon" style="display: none;">
                        <span class="material-symbols-outlined text-green-500 text-2xl">check_circle</span>
                    </button>
                </td>
                <td class="px-6 py-4 font-medium text-[#0d171b] dark:text-white">
                    <div class="cell-description-display truncate">${safeDescription}</div>
                    <div class="cell-description-edit hidden">
                        <input type="text" value="${safeDescription}" data-field="description" maxlength="35" size="1" class="inline-edit-input">
                    </div>
                </td>
                <td class="px-6 py-4 text-sm text-gray-500">
                    <div class="cell-date-display whitespace-nowrap">
                        <span class="date-full">${formattedDate}</span>
                        <span class="date-short">${shortDate}</span>
                    </div>
                    <div class="cell-date-edit hidden">
                        <input type="date" value="${formattedDate}" data-field="date" class="inline-edit-input dark:text-white dark:bg-gray-800 date-input-field">
                    </div>
                </td>
                <td class="px-6 py-4 text-sm text-gray-500">
                    <div class="cell-member-display truncate" data-member-id="${safeMemberId}">
                        ${safeMemberName}
                    </div>
                    <div class="cell-member-edit hidden">
                        <select data-field="member_id" class="inline-edit-select dark:text-white dark:bg-gray-800">
                            <option value="${safeMemberId}" selected>${safeMemberName}</option>
                        </select>
                    </div>
                </td>
                <td class="px-6 py-4 mobile-hide-column">
                    <div class="flex items-center justify-center w-full">
                        <button type="button" data-toggle="realized" data-item-id="item-${data.id}" data-current-state="${data.realized ? 'true' : 'false'}"
                                class="realized-toggle relative inline-block w-10 h-6 transition duration-200 ease-in-out rounded-full cursor-pointer ${data.realized ? 'bg-green-500' : 'bg-gray-300 dark:bg-gray-600'}">
                            <span class="absolute left-1 top-1 inline-block w-4 h-4 transition-transform duration-200 ease-in-out transform bg-white rounded-full ${data.realized ? 'translate-x-4' : ''}"></span>
                        </button>
                    </div>
                </td>
                <td class="px-6 py-4 mobile-hide-column">
                    <div class="flex items-center justify-center w-full">
                        ${!isChild ? `
                        <button type="button" data-action="toggle-fixed" data-item-id="item-${data.id}"
                                class="fixed-toggle-btn inline-flex items-center justify-center w-8 h-8 rounded transition-all duration-200 ${data.is_fixed ? 'bg-blue-600 text-white hover:bg-blue-700' : 'bg-gray-200 dark:bg-gray-700 text-gray-400 dark:text-gray-500 hover:bg-blue-200 dark:hover:bg-blue-900/30'}"
                                title="Mark as recurring expense">
                            <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8m0-5v5h5" />
                            </svg>
                        </button>
                        ${data.is_fixed && Number(data.recurrence_total || 0) > 0 ? `<button type="button" data-action="edit-recurrence" data-item-id="item-${data.id}" class="recurrence-count-badge ml-1 px-1.5 py-0.5 rounded text-[11px] font-semibold bg-blue-100 dark:bg-blue-900/40 text-blue-700 dark:text-blue-300 whitespace-nowrap">${Number(data.recurrence_current || 1)}/${Number(data.recurrence_total)}</button>` : ''}` : ''}
                    </div>
                </td>
                <td class="px-6 py-4 text-right text-primary">
                    <div class="cell-budget-display amount-cell-with-actions whitespace-nowrap">
                        ${formattedAmount}
                        <div class="mobile-actions-btns">
                            <button type="button" data-action="edit" data-row-id="item-${data.id}" class="mobile-action-btn edit-btn">
                                <span class="material-symbols-outlined">edit</span>
                            </button>
                            <button type="button" data-action="delete" data-row-id="item-${data.id}" class="mobile-action-btn delete-btn">
                                <span class="material-symbols-outlined">delete</span>
                            </button>
                        </div>
                    </div>
                    <div class="cell-budget-edit hidden">
                        <input type="text" inputmode="decimal" size="1" value="${rawAmount}" data-field="amount" class="inline-edit-input text-right">
                    </div>
                </td>
                <td class="px-6 py-4 whitespace-nowrap mobile-hide-column">
                    <div class="actions-display flex items-center justify-center gap-1">
                        <button type="button" data-action="edit" data-row-id="item-${data.id}" class="p-1 text-slate-500 hover:text-primary"><span class="material-symbols-outlined text-lg">edit</span></button>
                        <button type="button" data-action="delete" data-row-id="item-${data.id}" class="p-1 text-slate-500 hover:text-red-500"><span class="material-symbols-outlined text-lg">delete</span></button>
                    </div>
                    <div class="actions-edit hidden flex items-center justify-center gap-1">
                        <button type="button" data-action="save" data-row-id="item-${data.id}" class="p-1 text-primary hover:text-primary/80"><span class="material-symbols-outlined text-lg">check</span></button>
                        <button type="button" data-action="cancel" data-row-id="item-${data.id}" class="p-1 text-slate-500 hover:text-red-500"><span class="material-symbols-outlined text-lg">close</span></button>
                    </div>
                </td>
            `;
            return tr;
        },


        /**
         * Update existing transaction
         */
        updateTransaction: function(transactionData, actor) {
            console.log('[FlowGroup RT] Updating transaction:', transactionData);

            // Robust FlowGroup ID check
            const currentFlowGroupId = 
                document.getElementById('flow-group-form')?.getAttribute('data-flow-group-id') || 
                window.FLOWGROUP_CONFIG?.flowGroupId ||
                document.getElementById('base-config')?.dataset?.flowGroupId;

            const transactionFlowGroupId = transactionData.flow_group_id || transactionData.flow_group?.id;

            if (!currentFlowGroupId || !transactionFlowGroupId || String(transactionFlowGroupId) !== String(currentFlowGroupId)) {
                return;
            }

            const row = document.getElementById(`item-${transactionData.id}`);
            if (!row) {
                console.warn('[FlowGroup RT] Transaction row not found:', `item-${transactionData.id}`);
                return;
            }

            // OWN ACTION CHECK: Skip if we are currently editing this row
            const baseConfig = document.getElementById('base-config');
            const currentUserId = baseConfig?.dataset?.userId;
            const actorId = actor?.id;
            const isOwnAction = actorId && currentUserId && String(actorId) === String(currentUserId);

            if (row.getAttribute('data-mode') === 'edit' && !isOwnAction) {
                console.log('[FlowGroup RT] Row is being edited by current user, skipping update to avoid content loss');
                return;
            }
            try {
                // Update description display
                const descDisplay = row.querySelector('.cell-description-display');
                if (descDisplay) {
                    descDisplay.textContent = transactionData.description;
                }
                if (row.getAttribute('data-mode') !== 'edit') {
                    const descInput = row.querySelector('input[data-field="description"]');
                    if (descInput && transactionData.description !== undefined) {
                        descInput.value = transactionData.description;
                    }
                    const dateInput = row.querySelector('input[data-field="date"]');
                    if (dateInput && transactionData.date) {
                        dateInput.value = transactionData.date;
                    }
                    const amountInput = row.querySelector('input[data-field="amount"]');
                    if (amountInput && transactionData.amount !== undefined && typeof window.formatAmountForInput === 'function') {
                        amountInput.value = window.formatAmountForInput(
                            transactionData.amount,
                            window.FLOWGROUP_CONFIG?.thousandSeparator || '.',
                            window.FLOWGROUP_CONFIG?.decimalSeparator || ','
                        );
                    }
                }

                // Update amount display (preserve mobile action buttons!)
                const amountDisplay = row.querySelector('.cell-budget-display');
                if (amountDisplay && transactionData.amount !== undefined) {
                    const amountValue = parseFloat(transactionData.amount || 0);
                    // Explicitly use FLOWGROUP_CONFIG like dashboard.js toggleIncomeRealized does
                    const formattedAmount = typeof window.formatCurrency === 'function'
                        ? window.formatCurrency(amountValue, window.FLOWGROUP_CONFIG?.currencySymbol || '$', window.FLOWGROUP_CONFIG?.thousandSeparator || '.', window.FLOWGROUP_CONFIG?.decimalSeparator || ',')
                        : amountValue.toFixed(2);
                    
                    // Don't use textContent as it removes mobile action buttons!
                    // Instead, find/create text node or update only the text part
                    const mobileActions = amountDisplay.querySelector('.mobile-actions-btns');

                    if (mobileActions) {
                        // Mobile buttons exist - preserve them
                        // Remove all text nodes and replace with new amount
                        Array.from(amountDisplay.childNodes).forEach(node => {
                            if (node.nodeType === Node.TEXT_NODE) {
                                node.remove();
                            }
                        });
                        // Insert formatted amount as first child (before mobile-actions-btns)
                        amountDisplay.insertBefore(document.createTextNode(formattedAmount + '\n                        '), amountDisplay.firstChild);
                    } else {
                        // No mobile buttons - safe to use textContent
                        amountDisplay.textContent = formattedAmount;
                    }
                }

                // Update date display: .date-full keeps the stored date verbatim
                // (YYYY-MM-DD); only the short label (dd/mm) is localized.
                if (transactionData.date) {
                    const dateFull = row.querySelector('.date-full');
                    const dateShort = row.querySelector('.date-short');
                    if (dateFull && dateShort) {
                        const shortDate = (typeof formatDateOnlyShort === 'function')
                            ? formatDateOnlyShort(transactionData.date)
                            : String(transactionData.date).slice(0, 10);
                        dateFull.textContent = transactionData.date;
                        dateShort.textContent = shortDate;
                    }
                    const closing = window.FLOWGROUP_CONFIG?.cardClosingDate || '';
                    if (window.FLOWGROUP_CONFIG?.isCardView &&
                        row.getAttribute('data-bill-bucket') !== 'legacy_migration') {
                        const isNextBill = !!(closing && transactionData.date > closing);
                        row.setAttribute('data-bill-bucket', isNextBill ? 'next' : 'current');
                        row.classList.toggle('next-bill-expense-row', isNextBill);
                        if (isNextBill) {
                            row.setAttribute('title', window.FLOWGROUP_CONFIG?.i18n?.nextBill || 'Next bill');
                        } else {
                            row.removeAttribute('title');
                        }
                    }
                }

                // Update member display
                if (transactionData.member !== undefined) {
                    const memberDisplay = row.querySelector('.cell-member-display');
                    if (memberDisplay) {
                        memberDisplay.textContent = transactionData.member || '-';
                        if (transactionData.member_id) {
                            memberDisplay.setAttribute('data-member-id', transactionData.member_id);
                        }
                    }
                }

                // Update data attributes
                row.setAttribute('data-amount', transactionData.amount);
                row.setAttribute('data-realized', transactionData.realized ? 'true' : 'false');
                row.setAttribute('data-fixed', transactionData.is_fixed ? 'true' : 'false');

                // Update realized toggle
                const toggleBtn = row.querySelector('.realized-toggle');
                if (toggleBtn) {
                    const toggleCircle = toggleBtn.querySelector('span');
                    if (transactionData.realized) {
                        toggleBtn.classList.remove('bg-gray-300', 'dark:bg-gray-600');
                        toggleBtn.classList.add('bg-green-500');
                        if (toggleCircle) toggleCircle.classList.add('translate-x-4');
                    } else {
                        toggleBtn.classList.remove('bg-green-500');
                        toggleBtn.classList.add('bg-gray-300', 'dark:bg-gray-600');
                        if (toggleCircle) toggleCircle.classList.remove('translate-x-4');
                    }
                }

                // Update desktop fixed toggle button
                const fixedToggleBtn = row.querySelector('.fixed-toggle-btn');
                if (fixedToggleBtn) {
                    if (transactionData.is_fixed) {
                        fixedToggleBtn.classList.remove('bg-gray-200', 'dark:bg-gray-700', 'text-gray-400', 'dark:text-gray-500', 'hover:bg-blue-200', 'dark:hover:bg-blue-900/30');
                        fixedToggleBtn.classList.add('bg-blue-600', 'text-white', 'hover:bg-blue-700');
                    } else {
                        fixedToggleBtn.classList.remove('bg-blue-600', 'text-white', 'hover:bg-blue-700');
                        fixedToggleBtn.classList.add('bg-gray-200', 'dark:bg-gray-700', 'text-gray-400', 'dark:text-gray-500', 'hover:bg-blue-200', 'dark:hover:bg-blue-900/30');
                    }
                }

                // Update mobile fixed button
                const mobileFixedBtn = row.querySelector('.mobile-fixed-btn');
                if (mobileFixedBtn) {
                    if (transactionData.is_fixed) {
                        mobileFixedBtn.classList.add('active');
                    } else {
                        mobileFixedBtn.classList.remove('active');
                    }
                }

                // Update row classes for fixed status (mobile border)
                if (transactionData.is_fixed) {
                    row.classList.add('row-fixed');
                } else {
                    row.classList.remove('row-fixed');
                }

                // Update row classes for realized status
                if (transactionData.realized) {
                    row.classList.remove('row-not-realized');
                    row.classList.add('row-realized');
                } else {
                    row.classList.remove('row-realized');
                    row.classList.add('row-not-realized');
                }

                // Highlight the updated row
                if (window.RealtimeUI && window.RealtimeUI.utils && window.RealtimeUI.utils.highlightElement) {
                    window.RealtimeUI.utils.highlightElement(row, 2000);
                }

                console.log('[FlowGroup RT] Transaction updated successfully:', transactionData.id);

                // Update summary locally after update (critical for amount changes!)
                if (typeof window.updateSummary === 'function') {
                    window.updateSummary();
                }
                if (typeof window.updateBudgetWarning === 'function') {
                    window.updateBudgetWarning();
                }
            } catch (error) {
                console.error('[FlowGroup RT] Error updating transaction:', error);
            }
        },

        /**
         * Remove transaction from the list
         */
        removeTransaction: function(transactionId) {
            console.log('[FlowGroup RT] Removing transaction:', transactionId);

            const row = document.getElementById(`item-${transactionId}`);
            if (!row) {
                console.warn('[FlowGroup RT] Transaction row not found');
                return;
            }

            // Fade out animation
            row.style.transition = 'opacity 0.3s ease';
            row.style.opacity = '0';

            setTimeout(() => {
                if (row.parentNode) {
                    row.parentNode.removeChild(row);
                    console.log('[FlowGroup RT] Transaction removed successfully');

                    // Update summary and budget warning locally after removal
                    if (typeof window.updateSummary === 'function') {
                        window.updateSummary();
                    }
                    if (typeof window.updateBudgetWarning === 'function') {
                        window.updateBudgetWarning();
                    }
                }
            }, 300);
        },

        /**
         * Update FlowGroup details (name, budget, checkboxes, etc.)
         */
        updateFlowGroup: function(flowgroupData, actor) {
            console.log('[FlowGroup RT] Updating FlowGroup:', flowgroupData);

            // Check if this is the current FlowGroup
            const currentFlowGroupId = document.getElementById('flow-group-form')?.getAttribute('data-flow-group-id');
            if (!currentFlowGroupId || flowgroupData.id != currentFlowGroupId) {
                return;
            }

            try {
                // Update name in title
                const titleElement = document.querySelector('h1.text-3xl');
                if (titleElement && flowgroupData.name) {
                    const backArrow = titleElement.querySelector('a');
                    if (backArrow) {
                        const textNode = titleElement.childNodes[titleElement.childNodes.length - 1];
                        if (textNode) {
                            textNode.textContent = ' ' + flowgroupData.name;
                        }
                    }
                }

                // Update name input
                const nameInput = document.getElementById('id_name');
                if (nameInput && flowgroupData.name) {
                    nameInput.value = flowgroupData.name;
                }

                // Update budgeted_amount input with money mask formatting
                // Backend sends "2500.00" format (value in reais, NOT cents)
                const budgetInput = document.getElementById('id_budgeted_amount');
                if (budgetInput && flowgroupData.budgeted_amount !== undefined && flowgroupData.budgeted_amount !== null) {
                    const decimalSep = window.FLOWGROUP_CONFIG?.decimalSeparator || ',';
                    const thousandSep = window.FLOWGROUP_CONFIG?.thousandSeparator || '.';
                    const rawBudget = typeof window.parseLocaleNumber === 'function'
                        ? window.parseLocaleNumber(String(flowgroupData.budgeted_amount), thousandSep, decimalSep)
                        : String(flowgroupData.budgeted_amount);
                    if (typeof window.formatAmountForInput === 'function') {
                        budgetInput.value = window.formatAmountForInput(rawBudget, thousandSep, decimalSep);
                    } else {
                        const num = parseFloat(rawBudget);
                        budgetInput.value = isNaN(num)
                            ? ('0' + decimalSep + '00')
                            : num.toFixed(2).replace('.', decimalSep);
                    }
                }

                // Update checkboxes
                const isSharedCheckbox = document.getElementById('id_is_shared');
                if (isSharedCheckbox) {
                    isSharedCheckbox.checked = flowgroupData.is_shared;
                }

                const isKidsGroupCheckbox = document.getElementById('id_is_kids_group');
                if (isKidsGroupCheckbox) {
                    isKidsGroupCheckbox.checked = flowgroupData.is_kids_group;
                }

                const isInvestmentCheckbox = document.getElementById('id_is_investment');
                if (isInvestmentCheckbox) {
                    isInvestmentCheckbox.checked = flowgroupData.is_investment;
                }

                const isCreditCardCheckbox = document.getElementById('id_is_credit_card');
                if (isCreditCardCheckbox) {
                    isCreditCardCheckbox.checked = flowgroupData.is_credit_card;

                    // Show/hide credit card closed button based on checkbox
                    const closedBtnContainer = document.querySelector('[data-action="toggle-creditcard-closed"]')?.closest('.flex, .inline-flex');
                    if (closedBtnContainer) {
                        if (flowgroupData.is_credit_card) {
                            closedBtnContainer.style.display = '';
                        } else {
                            closedBtnContainer.style.display = 'none';
                        }
                    }

                    // Show/hide the linked-card dropdown alongside the checkbox
                    // (card containers run the simplified card view: keep hidden)
                    const isCardView = (function () {
                        const configEl = document.getElementById('flowgroup-config');
                        return !!(configEl &&
                            configEl.getAttribute('data-is-card-view') === 'true');
                    })();
                    const linkedCardContainer = document.getElementById('linked-card-container');
                    if (linkedCardContainer) {
                        linkedCardContainer.style.display =
                            (flowgroupData.is_credit_card && !isCardView) ? 'flex' : 'none';
                        if (!flowgroupData.is_credit_card) {
                            const linkedSelect = document.getElementById('id_linked_card');
                            if (linkedSelect) linkedSelect.value = '';
                        }
                    }
                }

                // Update assigned members checkboxes (shared groups)
                // Template uses checkboxes inside #members-selection-container, not a select element
                if (flowgroupData.assigned_members) {
                    const membersContainer = document.getElementById('members-selection-container');
                    if (membersContainer) {
                        const currentUserId = parseInt(document.getElementById('base-config')?.dataset?.userId || window.USER_ID || '0');
                        const ownerId = flowgroupData.owner_id ? parseInt(flowgroupData.owner_id) : null;

                        const memberCheckboxes = membersContainer.querySelectorAll('input[name="assigned_members"]');
                        memberCheckboxes.forEach(checkbox => {
                            const memberId = parseInt(checkbox.value);

                            // Update checked state
                            checkbox.checked = flowgroupData.assigned_members.includes(memberId);

                            // Update disabled state: current user's checkbox should be disabled if they're not the owner
                            // This prevents self-removal from groups shared by others
                            if (memberId === currentUserId && ownerId !== null && currentUserId !== ownerId) {
                                checkbox.disabled = true;
                                // Update label visual state - more faded appearance
                                const label = checkbox.closest('label');
                                if (label) {
                                    // Apply faded/disabled styles matching template
                                    label.classList.remove(
                                        'border-green-500/50', 'dark:border-green-500/30',
                                        'bg-green-50', 'dark:bg-green-900/20',
                                        'cursor-pointer', 'hover:bg-green-100', 'dark:hover:bg-green-900/30'
                                    );
                                    label.classList.add(
                                        'border-green-500/30', 'dark:border-green-500/20',
                                        'bg-green-50/50', 'dark:bg-green-900/10',
                                        'cursor-not-allowed', 'opacity-50', 'grayscale'
                                    );
                                    label.title = "You cannot remove yourself from a group shared by another user";

                                    // Update text color to faded gray
                                    const textSpan = label.querySelector('span.ml-2');
                                    if (textSpan) {
                                        textSpan.classList.remove('text-slate-700', 'dark:text-slate-200');
                                        textSpan.classList.add('text-slate-500', 'dark:text-slate-400');
                                    }
                                }
                            } else {
                                checkbox.disabled = false;
                                // Restore label visual state - normal appearance
                                const label = checkbox.closest('label');
                                if (label) {
                                    label.classList.remove(
                                        'border-green-500/30', 'dark:border-green-500/20',
                                        'bg-green-50/50', 'dark:bg-green-900/10',
                                        'cursor-not-allowed', 'opacity-50', 'grayscale'
                                    );
                                    label.classList.add(
                                        'border-green-500/50', 'dark:border-green-500/30',
                                        'bg-green-50', 'dark:bg-green-900/20',
                                        'cursor-pointer', 'hover:bg-green-100', 'dark:hover:bg-green-900/30'
                                    );
                                    label.removeAttribute('title');

                                    // Restore text color
                                    const textSpan = label.querySelector('span.ml-2');
                                    if (textSpan) {
                                        textSpan.classList.remove('text-slate-500', 'dark:text-slate-400');
                                        textSpan.classList.add('text-slate-700', 'dark:text-slate-200');
                                    }
                                }
                            }
                        });
                    }
                }

                // Update assigned children checkboxes (kids groups)
                // Template uses checkboxes inside #children-selection-container, not a select element
                if (flowgroupData.assigned_children) {
                    const childrenContainer = document.getElementById('children-selection-container');
                    if (childrenContainer) {
                        const childrenCheckboxes = childrenContainer.querySelectorAll('input[name="assigned_children"]');
                        childrenCheckboxes.forEach(checkbox => {
                            const childId = parseInt(checkbox.value);
                            checkbox.checked = flowgroupData.assigned_children.includes(childId);
                        });
                    }
                }

                // Show/hide members selection container based on is_shared and is_kids_group
                const membersContainer = document.getElementById('members-selection-container');
                if (membersContainer) {
                    // Show members container when is_shared is true AND is_kids_group is false
                    const shouldShow = flowgroupData.is_shared && !flowgroupData.is_kids_group;
                    membersContainer.style.display = shouldShow ? 'flex' : 'none';
                }

                // Show/hide children selection container based on is_kids_group
                const childrenContainer = document.getElementById('children-selection-container');
                if (childrenContainer) {
                    // Show children container when is_kids_group is true
                    const shouldShow = flowgroupData.is_kids_group;
                    childrenContainer.style.display = shouldShow ? 'flex' : 'none';
                }

                // Update recurring toggle button (desktop and mobile)
                // CRITICAL FIX: Update BOTH buttons (desktop and mobile)
                const recurringBtns = document.querySelectorAll('.recurring-btn');
                recurringBtns.forEach(recurringBtn => {
                    if (flowgroupData.is_recurring) {
                        recurringBtn.classList.remove('bg-blue-600/30', 'text-blue-600', 'dark:text-blue-400', 'hover:bg-blue-600/50');
                        recurringBtn.classList.add('bg-blue-600', 'text-white', 'hover:bg-blue-700');

                        // Update inner circle color
                        const innerCircle = recurringBtn.querySelector('span.flex');
                        if (innerCircle) {
                            innerCircle.classList.remove('bg-blue-700/50');
                            innerCircle.classList.add('bg-blue-800');
                        }
                    } else {
                        recurringBtn.classList.remove('bg-blue-600', 'text-white', 'hover:bg-blue-700');
                        recurringBtn.classList.add('bg-blue-600/30', 'text-blue-600', 'dark:text-blue-400', 'hover:bg-blue-600/50');

                        // Update inner circle color
                        const innerCircle = recurringBtn.querySelector('span.flex');
                        if (innerCircle) {
                            innerCircle.classList.remove('bg-blue-800');
                            innerCircle.classList.add('bg-blue-700/50');
                        }
                    }
                });

                // Update kids realized toggle button
                if (flowgroupData.is_kids_group) {
                    const kidsRealizedBtn = document.querySelector('[data-action="toggle-kids-realized"]');
                    if (kidsRealizedBtn && window.FLOWGROUP_CONFIG) {
                        const icon = kidsRealizedBtn.querySelector('span.material-symbols-outlined');
                        const text = kidsRealizedBtn.querySelector('span:not(.material-symbols-outlined)');
                        if (flowgroupData.realized) {
                            kidsRealizedBtn.classList.remove('bg-gray-200', 'dark:bg-gray-700', 'text-gray-700', 'dark:text-gray-300');
                            kidsRealizedBtn.classList.add('bg-green-500', 'text-white');
                            kidsRealizedBtn.setAttribute('data-current-state', 'true');
                            if (icon) icon.textContent = 'check_circle';
                            if (text) text.textContent = window.FLOWGROUP_CONFIG.i18n.realized || 'Realized';
                        } else {
                            kidsRealizedBtn.classList.remove('bg-green-500', 'text-white');
                            kidsRealizedBtn.classList.add('bg-gray-200', 'dark:bg-gray-700', 'text-gray-700', 'dark:text-gray-300');
                            kidsRealizedBtn.setAttribute('data-current-state', 'false');
                            if (icon) icon.textContent = 'cancel';
                            if (text) text.textContent = window.FLOWGROUP_CONFIG.i18n.notRealized || 'Not Realized';
                        }
                    }
                }

                // Update credit card closed toggle button
                if (flowgroupData.is_credit_card) {
                    const closedBtn = document.querySelector('[data-action="toggle-creditcard-closed"]');
                    if (closedBtn && window.FLOWGROUP_CONFIG) {
                        const icon = closedBtn.querySelector('span.material-symbols-outlined');
                        const text = closedBtn.querySelector('span:not(.material-symbols-outlined)');
                        if (flowgroupData.closed) {
                            closedBtn.classList.remove('bg-gray-200', 'dark:bg-gray-700', 'text-gray-700', 'dark:text-gray-300');
                            closedBtn.classList.add('bg-green-500', 'text-white');
                            closedBtn.setAttribute('data-current-state', 'true');
                            if (icon) icon.textContent = 'check_circle';
                            if (text) text.textContent = window.FLOWGROUP_CONFIG.i18n.billClosed || 'Bill Closed';
                        } else {
                            closedBtn.classList.remove('bg-green-500', 'text-white');
                            closedBtn.classList.add('bg-gray-200', 'dark:bg-gray-700', 'text-gray-700', 'dark:text-gray-300');
                            closedBtn.setAttribute('data-current-state', 'false');
                            if (icon) icon.textContent = 'cancel';
                            if (text) text.textContent = window.FLOWGROUP_CONFIG.i18n.billOpen || 'Bill Open';
                        }
                    }
                }

                // Update totals display in the totals row (both desktop and mobile)
                // Use explicit FLOWGROUP_CONFIG like dashboard.js pattern
                const currencySymbol = window.FLOWGROUP_CONFIG?.currencySymbol || '$';
                const thousandSep = window.FLOWGROUP_CONFIG?.thousandSeparator || '.';
                const decimalSep = window.FLOWGROUP_CONFIG?.decimalSeparator || ',';

                const estimatedDisplayDesktop = document.getElementById('total-expenses-desktop');
                const estimatedDisplayMobile = document.getElementById('total-expenses-mobile');
                if (flowgroupData.total_estimated) {
                    const formattedEstimated = typeof window.formatCurrency === 'function'
                        ? window.formatCurrency(flowgroupData.total_estimated, currencySymbol, thousandSep, decimalSep)
                        : flowgroupData.total_estimated;
                    if (estimatedDisplayDesktop) estimatedDisplayDesktop.textContent = formattedEstimated;
                    if (estimatedDisplayMobile) estimatedDisplayMobile.textContent = formattedEstimated;
                }

                const realizedDisplayDesktop = document.getElementById('total-realized-desktop');
                const realizedDisplayMobile = document.getElementById('total-realized-mobile');
                if (flowgroupData.total_realized) {
                    const formattedRealized = typeof window.formatCurrency === 'function'
                        ? window.formatCurrency(flowgroupData.total_realized, currencySymbol, thousandSep, decimalSep)
                        : flowgroupData.total_realized;
                    if (realizedDisplayDesktop) realizedDisplayDesktop.textContent = formattedRealized;
                    if (realizedDisplayMobile) realizedDisplayMobile.textContent = formattedRealized;
                }

                // Issue #44 (comment 322): Next bill (card view) — the payload
                // carries the authoritative server-side projection; keep the
                // rows in sync live instead of waiting for a reload.
                this.updateCardBillNext(flowgroupData, currencySymbol, thousandSep, decimalSep);

                // Update overbudget warning based on backend calculation
                console.log('[FlowGroup RT] Budget warning from backend:', flowgroupData.budget_warning);
                console.log('[FlowGroup RT] Estimated:', flowgroupData.total_estimated, 'Budgeted:', flowgroupData.budgeted_amount);
                this.updateOverbudgetWarningFromBackend(flowgroupData.budget_warning || false, flowgroupData.total_estimated);

                console.log('[FlowGroup RT] FlowGroup updated successfully');
            } catch (error) {
                console.error('[FlowGroup RT] Error updating FlowGroup:', error);
            }
        },

        /**
         * Issue #44 (comment 322): keep the card's Next bill rows in sync
         * with the canonical flowgroup payload. Updates values in place when
         * the rows exist, builds them when a due day is added after load,
         * and hides everything when the projection becomes unavailable.
         */
        updateCardBillNext: function (flowgroupData, currencySymbol, thousandSep, decimalSep) {
            const next = flowgroupData.next_bill_total;
            if (typeof next === 'undefined') {
                return; // payload without the field: nothing to sync
            }

            const nextBillLabel = window.FLOWGROUP_CONFIG?.i18n?.nextBill || 'Next bill:';
            const formatValue = typeof window.formatCurrency === 'function'
                ? window.formatCurrency(next, currencySymbol, thousandSep, decimalSep)
                : currencySymbol + ' ' + next;

            let desktopValue = document.getElementById('card-bill-next-desktop');
            let mobileValue = document.getElementById('card-bill-next-mobile-value');
            let mobileValueRow = document.getElementById('card-bill-next-mobile');

            if (next === null || next === '') {
                const desktopRow = desktopValue ? desktopValue.closest('.text-sm') : null;
                [desktopRow, mobileValueRow,
                 document.getElementById('card-bill-next-label-desktop'),
                 document.getElementById('card-bill-next-label-mobile')
                ].forEach(function (el) { if (el) el.classList.add('hidden'); });
                return;
            }

            // Build the rows when the card rendered without the split
            // (e.g. a due day was added after the page loaded).
            if (!desktopValue) {
                const desktopAmountCol = document.querySelector('.totals-amount-desktop');
                if (desktopAmountCol) {
                    const row = document.createElement('div');
                    row.className = 'text-sm';
                    desktopValue = document.createElement('span');
                    desktopValue.id = 'card-bill-next-desktop';
                    desktopValue.className = 'text-xs font-semibold text-gray-500 dark:text-gray-400';
                    row.appendChild(desktopValue);
                    desktopAmountCol.appendChild(row);
                }
            }
            if (!mobileValue) {
                const mobileAmountCol = document.querySelector('.totals-amount-mobile');
                if (mobileAmountCol) {
                    mobileValueRow = document.createElement('div');
                    mobileValueRow.className = 'text-sm flex justify-end items-center gap-2';
                    mobileValueRow.id = 'card-bill-next-mobile';
                    const label = document.createElement('span');
                    label.className = 'totals-label text-xs uppercase';
                    label.textContent = nextBillLabel;
                    mobileValue = document.createElement('span');
                    mobileValue.id = 'card-bill-next-mobile-value';
                    mobileValue.className = 'text-xs font-semibold text-gray-500 dark:text-gray-400';
                    mobileValueRow.appendChild(label);
                    mobileValueRow.appendChild(mobileValue);
                    mobileAmountCol.appendChild(mobileValueRow);
                }
            }
            // Legend rows when the split was absent at render time
            if (!document.getElementById('card-bill-next-label-desktop')) {
                const desktopLabelCol = document.querySelector('.totals-fixed-col .flex.flex-col.gap-1');
                if (desktopLabelCol) {
                    const row = document.createElement('div');
                    row.className = 'text-sm';
                    row.id = 'card-bill-next-label-desktop';
                    const label = document.createElement('span');
                    label.className = 'totals-label text-xs uppercase';
                    label.textContent = nextBillLabel;
                    row.appendChild(label);
                    desktopLabelCol.appendChild(row);
                }
            }
            if (!document.getElementById('card-bill-next-label-mobile')) {
                const mobileLabelCol = document.querySelector('.totals-member-col .flex.flex-col.gap-1');
                if (mobileLabelCol) {
                    const row = document.createElement('div');
                    row.className = 'text-sm';
                    row.id = 'card-bill-next-label-mobile';
                    const label = document.createElement('span');
                    label.className = 'totals-label text-xs uppercase';
                    label.textContent = nextBillLabel;
                    row.appendChild(label);
                    mobileLabelCol.appendChild(row);
                }
            }

            if (desktopValue) {
                desktopValue.textContent = formatValue;
                desktopValue.setAttribute('data-card-bill-next', next);
                desktopValue.closest('.text-sm')?.classList.remove('hidden');
            }
            if (mobileValue) {
                mobileValue.textContent = formatValue;
                mobileValue.setAttribute('data-card-bill-next', next);
            }
            if (mobileValueRow) {
                mobileValueRow.classList.remove('hidden');
            }
            ['card-bill-next-label-desktop', 'card-bill-next-label-mobile'].forEach(function (id) {
                const el = document.getElementById(id);
                if (el) el.classList.remove('hidden');
            });
        },

        /**
         * Handle FlowGroup deletion
         */
        handleFlowGroupDeleted: function(data) {
            console.log('[FlowGroup RT] FlowGroup deleted event received:', data);

            // Extract FlowGroup data from WebSocket message structure
            const flowgroupData = data.data || data;
            const flowgroupId = flowgroupData.id;
            const flowgroupName = flowgroupData.name || '';

            console.log('[FlowGroup RT] Target FlowGroup ID:', flowgroupId);

            // Check if this is the current FlowGroup
            const currentFlowGroupId = document.getElementById('flow-group-form')?.getAttribute('data-flow-group-id');
            console.log('[FlowGroup RT] Current page FlowGroup ID:', currentFlowGroupId);

            if (!currentFlowGroupId || flowgroupId != currentFlowGroupId) {
                console.log('[FlowGroup RT] Deletion is for a different group, ignoring');
                return;
            }

            // Prepare message based on who deleted
            let title, message, iconColor, iconBgColor;

            // REMOVED isOwnAction check - we want the modal to appear in all tabs 
            // if they are viewing the deleted group, regardless of user ID (e.g. same user in 2 tabs)
            
            title = window.FLOWGROUP_CONFIG?.i18n?.flowGroupDeletedTitle || 'FlowGroup Deleted';
            const actorName = data.actor ? data.actor.username : (window.FLOWGROUP_CONFIG?.i18n?.anotherUser || 'another user');
            const deletedByText = window.FLOWGROUP_CONFIG?.i18n?.flowGroupDeletedByUser || 'This FlowGroup was deleted by';
            message = `${deletedByText} <strong>${actorName}</strong>.`;
            iconColor = "text-red-600 dark:text-red-400";
            iconBgColor = "bg-red-100 dark:bg-red-900/30";

            // Show modal informing user using standardized GenericModal
            if (window.GenericModal) {
                const modalType = 'warning';
                const okText = window.FLOWGROUP_CONFIG?.i18n?.ok || 'OK';
                
                window.GenericModal.show({
                    title: title,
                    message: message,
                    type: modalType,
                    buttons: [{
                        text: okText,
                        primary: true,
                        onClick: function() {
                            console.log('[FlowGroup RT] OK clicked, redirecting to dashboard');
                            window.location.href = window.FLOWGROUP_CONFIG?.urls?.dashboard || '/';
                        }
                    }]
                });
            } else {
                console.error('[FlowGroup RT] GenericModal not available, falling back to alert');
                alert(message);
                window.location.href = window.FLOWGROUP_CONFIG?.urls?.dashboard || '/';
            }
        },

        /**
         * Update overbudget warning based on backend calculation
         * NO frontend calculations - backend sends budget_warning flag and total_estimated
         */
        updateOverbudgetWarningFromBackend: function(showWarning, totalEstimated) {
            if (window.FLOWGROUP_CONFIG?.isCardView) {
                const existing = document.getElementById('budget-warning-container');
                if (existing) existing.classList.add('hidden');
                return;
            }
            console.log('[FlowGroup RT] Updating overbudget warning, show:', showWarning, 'totalEstimated:', totalEstimated);

            // Find the budget warning container
            let warningContainer = document.getElementById('budget-warning-container');
            const warningText = document.getElementById('budget-warning-text');

            if (showWarning) {
                // Format the total estimated value using explicit FLOWGROUP_CONFIG
                let formattedTotal = '';
                if (totalEstimated) {
                    const currencySymbol = window.FLOWGROUP_CONFIG?.currencySymbol || '$';
                    const thousandSep = window.FLOWGROUP_CONFIG?.thousandSeparator || '.';
                    const decimalSep = window.FLOWGROUP_CONFIG?.decimalSeparator || ',';
                    formattedTotal = typeof window.formatCurrency === 'function'
                        ? window.formatCurrency(totalEstimated, currencySymbol, thousandSep, decimalSep)
                        : totalEstimated;
                }

                // Build the warning message
                const estimatedExpenses = window.FLOWGROUP_CONFIG?.i18n?.estimatedExpenses || 'Estimated expenses';
                const exceedBudget = window.FLOWGROUP_CONFIG?.i18n?.exceedBudget || 'exceed the budgeted amount';
                const warningMessage = formattedTotal
                    ? `${estimatedExpenses} (${formattedTotal}) ${exceedBudget}`
                    : `${estimatedExpenses} ${exceedBudget}`;

                // If it exists, just show it and update text
                if (warningContainer) {
                    warningContainer.classList.remove('hidden');
                    if (warningText) {
                        warningText.textContent = warningMessage;
                    }
                } else {
                    // Create it if it really doesn't exist (fallback)
                    const headerArea = document.querySelector('h1.text-3xl');
                    if (!headerArea) {
                        console.warn('[FlowGroup RT] Could not find header area for warning');
                        return;
                    }

                    warningContainer = document.createElement('div');
                    warningContainer.id = 'budget-warning-container';
                    warningContainer.className = 'bg-yellow-50 dark:bg-yellow-900/20 border-l-4 border-yellow-400 dark:border-yellow-500 p-4 mb-6 rounded';

                    const innerHtml = `
                        <div class="flex">
                            <div class="flex-shrink-0">
                                <span class="material-symbols-outlined text-yellow-400">warning</span>
                            </div>
                            <div class="ml-3">
                                <p class="text-sm text-yellow-700 dark:text-yellow-300">
                                    <strong>${window.FLOWGROUP_CONFIG?.i18n?.budgetWarning || 'Budget Warning:'}</strong> <span id="budget-warning-text">${warningMessage}</span>
                                </p>
                            </div>
                        </div>
                    `;
                    warningContainer.innerHTML = innerHtml;
                    headerArea.parentNode.insertBefore(warningContainer, headerArea.nextSibling);
                }
                console.log('[FlowGroup RT] Overbudget warning shown');
            } else {
                // Hide warning if it exists
                if (warningContainer) {
                    warningContainer.classList.add('hidden');
                    console.log('[FlowGroup RT] Overbudget warning hidden');
                }
            }
        }
    };

    /**
     * v1.8.1 (T18): Re-sort the item rows after a remote (or own) reorder
     * broadcast. data: {currency, flow_group_id, items: [{id, order}]}.
     */
    window.FlowGroupRealtime.reorderItems = function(data, actor) {
        console.log('[FlowGroup RT] Reordering items:', data);

        if (!data || !Array.isArray(data.items) || data.items.length === 0) {
            console.warn('[FlowGroup RT] Reorder payload missing items, skipping');
            return;
        }

        // Only apply reorders belonging to the FlowGroup shown on this page
        const currentFlowGroupId =
            document.getElementById('flow-group-form')?.getAttribute('data-flow-group-id') ||
            window.FLOWGROUP_CONFIG?.flowGroupId ||
            document.getElementById('base-config')?.dataset?.flowGroupId;
        if (currentFlowGroupId && data.flow_group_id &&
            String(data.flow_group_id) !== String(currentFlowGroupId)) {
            console.log('[FlowGroup RT] SKIPPING reorder: not this FlowGroup');
            return;
        }

        const tbody = document.getElementById('expense-items-body');
        if (!tbody) {
            console.warn('[FlowGroup RT] Items tbody not found (#expense-items-body)');
            return;
        }

        // Map of item id -> new order
        const orderMap = {};
        data.items.forEach(function(item) {
            orderMap[String(item.id)] = item.order;
        });

        // Update data-order attributes on the affected rows
        const rows = Array.from(tbody.querySelectorAll('tr[id^="item-"]')).filter(function(row) {
            const id = row.id.replace('item-', '');
            return id !== 'NEW' && id !== 'new-item-template';
        });
        rows.forEach(function(row) {
            const itemId = row.getAttribute('data-item-id') || row.id.replace('item-', '');
            if (orderMap[String(itemId)] !== undefined) {
                row.dataset.order = orderMap[String(itemId)];
            }
        });

        // Sort rows by order and re-append them in the new sequence
        rows.sort(function(a, b) {
            const orderA = parseInt(a.dataset.order, 10);
            const orderB = parseInt(b.dataset.order, 10);
            return (isNaN(orderA) ? 0 : orderA) - (isNaN(orderB) ? 0 : orderB);
        });
        const anchor = document.getElementById('new-item-template') || document.getElementById('totals-row');
        rows.forEach(function(row) {
            if (anchor) {
                tbody.insertBefore(row, anchor);
            } else {
                tbody.appendChild(row);
            }
        });

        console.log('[FlowGroup RT] Items reordered successfully');
    };

    // Listen for Transaction creation events
    document.addEventListener('realtime:transaction:created', function(event) {
        if (!document.getElementById('flowgroup-config')) return;
        if (window.FlowGroupRealtime && window.FlowGroupRealtime.addTransaction) {
            window.FlowGroupRealtime.addTransaction(event.detail.data, event.detail.actor);
        }
    });

    // Listen for Transaction update events
    document.addEventListener('realtime:transaction:updated', function(event) {
        if (!document.getElementById('flowgroup-config')) return;
        if (window.FlowGroupRealtime && window.FlowGroupRealtime.updateTransaction) {
            window.FlowGroupRealtime.updateTransaction(event.detail.data, event.detail.actor);
        }
    });

    // Listen for Transaction deletion events
    document.addEventListener('realtime:transaction:deleted', function(event) {
        if (!document.getElementById('flowgroup-config')) return;
        if (window.FlowGroupRealtime && window.FlowGroupRealtime.removeTransaction) {
            window.FlowGroupRealtime.removeTransaction(event.detail.data.id || event.detail.data.transaction_id);
        }
    });

    // Listen for FlowGroup update events
    document.addEventListener('realtime:flowgroup:updated', function(event) {
        if (!document.getElementById('flowgroup-config')) return;
        if (window.FlowGroupRealtime && window.FlowGroupRealtime.updateFlowGroup) {
            window.FlowGroupRealtime.updateFlowGroup(event.detail.data, event.detail.actor);
        }
    });

    // Listen for FlowGroup deletion events
    document.addEventListener('realtime:flowgroup:deleted', function(event) {
        if (!document.getElementById('flowgroup-config')) return;
        if (window.FlowGroupRealtime && window.FlowGroupRealtime.handleFlowGroupDeleted) {
            // Pass the full event.detail which contains data and actor
            window.FlowGroupRealtime.handleFlowGroupDeleted(event.detail);
        }
    });

    // v1.8.1 (T18): listen for item reorder events. Applying a remote
    // order is idempotent (rows already in that order stay put) and keeps
    // data-order attributes in sync, so no own-action skip is needed.
    document.addEventListener('realtime:flowgroup:items:reordered', function(event) {
        if (!document.getElementById('flowgroup-config')) return;
        if (window.FlowGroupRealtime && window.FlowGroupRealtime.reorderItems) {
            window.FlowGroupRealtime.reorderItems(event.detail.data, event.detail.actor);
        }
    });

    console.log('[FlowGroup RT] Real-time updates initialized');
})();
