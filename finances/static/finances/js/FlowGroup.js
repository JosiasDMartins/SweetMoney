/**
 * FlowGroup.js - FlowGroup page functionality
 * PHASE 3 CSP Compliance: All inline scripts moved to external file
 * Version: 20261229-002 - Lock recurring toggle while adding or editing items
 * Previous: 20261228-004 - Use named submit handler so FlowGroup form saves in strict mode
 * Previous: 20261224-001 - Use formatDateOnlyShort to prevent date-only off-by-one shifts
 * Previous: 20261218-001 - Fix Edit Bill unlocking, Add New Item, duplicate click handlers, and mobile/tablet lock handling
 */

(function() {
'use strict';

function _onDoc(type, fn, opts) {
    if (window.SMPage && window.SMPage.activePage === 'flowgroup') {
        window.SMPage.on(document, type, fn, opts);
    } else {
        document.addEventListener(type, fn, opts);
    }
}

function _initFlowGroupFormGuard() {
    // CRITICAL: Register form submit handler FIRST, before anything else
    const flowGroupForm = document.getElementById('flow-group-form');
    if (flowGroupForm) {
        function handleFlowGroupSubmit(event) {
            console.log('[FlowGroup CRITICAL] Form submit event triggered - PREVENTING ALL SUBMISSIONS');
            console.log('[FlowGroup CRITICAL] event.submitter:', event.submitter);
            console.log('[FlowGroup CRITICAL] event.submitter type:', event.submitter ? event.submitter.getAttribute('type') : 'null');

            // ALWAYS prevent default first
            event.preventDefault();
            event.stopPropagation();
            event.stopImmediatePropagation();

            // Check if the submit was triggered by the main save button
            const submitButton = event.submitter;
            if (submitButton && submitButton.getAttribute('type') === 'submit') {
                console.log('[FlowGroup CRITICAL] Main save button clicked - allowing submission');

                // CRITICAL FIX: Convert budgeted_amount to standard format before Django form submit
                const budgetInput = flowGroupForm.querySelector('input[name="budgeted_amount"]');
                if (budgetInput && budgetInput.value) {
                    const configEl = document.getElementById('flowgroup-config');
                    const decimalSep = configEl ? configEl.dataset.decimalSeparator : ',';
                    const thousandSep = configEl ? configEl.dataset.thousandSeparator : '.';

                    // Use parseLocaleNumber to get standard format
                    budgetInput.value = parseLocaleNumber(budgetInput.value, thousandSep, decimalSep);
                    console.log('[FlowGroup CRITICAL] Converted budget value to:', budgetInput.value);
                }

                // Remove named capture listener before native submit (strict-mode safe)
                flowGroupForm.removeEventListener('submit', handleFlowGroupSubmit, true);
                flowGroupForm.submit();
            } else {
                console.warn('[FlowGroup CRITICAL] Form submission BLOCKED - not from main save button');
            }

            return false;
        }
        flowGroupForm.addEventListener('submit', handleFlowGroupSubmit, true); // Use capture phase
        console.log('[FlowGroup CRITICAL] Form submit handler registered in CAPTURE phase');
    }

    // Initialize configuration from data attributes
    initFlowGroup();
}

function initFlowGroup() {
    // Initialize synchronization variables
    window.lastBackendBudgetBroadcast = 0;

    const config = document.getElementById('flowgroup-config');
    if (!config) {
        console.error('[FlowGroup] Config element not found');
        return;
    }

    // Store configuration globally
    window.FLOWGROUP_CONFIG = {
        decimalSeparator: config.dataset.decimalSeparator || ',',
        thousandSeparator: config.dataset.thousandSeparator || '.',
        currencySymbol: config.dataset.currencySymbol || '$',
        memberRoleForPeriod: config.dataset.memberRoleForPeriod || '',
        selectedPeriod: config.dataset.selectedPeriod || '',
        flowGroupId: config.dataset.flowGroupId || '',
        isCreditCard: config.dataset.isCreditCard === 'true',
        isCardView: config.dataset.isCardView === 'true',
        cardClosingDate: config.dataset.cardClosingDate || '',
        defaultDate: config.dataset.defaultDate || '',
        cardEditDefaultDate: config.dataset.cardEditDefaultDate || '',
        cardNextBillDefaultDate: config.dataset.cardNextBillDefaultDate || '',
        canAddNextBill: config.dataset.canAddNextBill === 'true',
        isClosed: config.dataset.isClosed === 'true',
        isBillLocked: config.dataset.isBillLocked === 'true',
        canEditClosedBill: config.dataset.canEditClosedBill === 'true',
        isEditingClosedBill: false,

        // URLs
        urls: {
            toggleKidsGroupRealized: config.dataset.urlToggleKidsGroupRealized,
            toggleFlowgroupRecurring: config.dataset.urlToggleFlowgroupRecurring,
            toggleCreditCardClosed: config.dataset.urlToggleCreditCardClosed,
            toggleTransactionFixed: config.dataset.urlToggleTransactionFixed,
            saveFlowItem: config.dataset.urlSaveFlowItem,
            deleteFlowItem: config.dataset.urlDeleteFlowItem,
            reorderFlowItems: config.dataset.urlReorderFlowItems,
            deleteFlowGroup: config.dataset.urlDeleteFlowGroup,
            dashboard: config.dataset.urlDashboard
        },

        // i18n strings
        i18n: {
            budgetWarning: config.dataset.i18nBudgetWarning,
            estimatedExpenses: config.dataset.i18nEstimatedExpenses,
            exceedBudget: config.dataset.i18nExceedBudget,
            overBudget: config.dataset.i18nOverBudget,
            markedAsGiven: config.dataset.i18nMarkedAsGiven,
            notGivenYet: config.dataset.i18nNotGivenYet,
            budgetMarkedAsGiven: config.dataset.i18nBudgetMarkedAsGiven,
            budgetMarkedAsNotGiven: config.dataset.i18nBudgetMarkedAsNotGiven,
            errorUpdatingStatus: config.dataset.i18nErrorUpdatingStatus,
            networkError: config.dataset.i18nNetworkError,
            groupMarkedRecurring: config.dataset.i18nGroupMarkedRecurring,
            groupNotRecurring: config.dataset.i18nGroupNotRecurring,
            errorUpdatingRecurring: config.dataset.i18nErrorUpdatingRecurring,
            billClosed: config.dataset.i18nBillClosed,
            billMarkedClosed: config.dataset.i18nBillMarkedClosed,
            billMarkedNotClosed: config.dataset.i18nBillMarkedNotClosed,
            billOpen: config.dataset.i18nBillOpen,
            editBill: config.dataset.i18nEditBill || 'Edit Bill',
            editBillTitle: config.dataset.i18nEditBillTitle || 'Unlock this closed or paid bill to make corrections',
            lockBill: config.dataset.i18nLockBill || 'Lock Bill',
            locked: config.dataset.i18nLocked || 'Locked',
            nextBill: config.dataset.i18nNextBill,
            closedBillDateError: config.dataset.i18nClosedBillDateError || 'This bill is closed. Choose a date after %(date)s for the next bill, or click Edit Bill to modify the closed bill.',
            movedToNextBill: config.dataset.i18nMovedToNextBill || 'Item added to Next Bill (%(period)s).',
            movedToBill: config.dataset.i18nMovedToBill || 'Item moved to Bill (%(period)s).',
            recurrenceModalTitle: config.dataset.i18nRecurrenceModalTitle || 'Recurring Occurrences',
            recurrenceModalLabel: config.dataset.i18nRecurrenceModalLabel || 'How many times? (0 = indefinite, e.g. 10 = 10x counting this one)',
            recurrenceEditTitle: config.dataset.i18nRecurrenceEditTitle || 'Click to change installment count (0 = indefinite)',
            save: config.dataset.i18nSave || 'Save',
            cancel: config.dataset.i18nCancel || 'Cancel',
            itemsMarkedRealized: config.dataset.i18nItemsMarkedRealized,
            pleaseSaveFlowGroupBeforeClosed: config.dataset.i18nPleaseSaveFlowGroupBeforeClosed,
            pleaseSaveFlowGroupBeforeRealized: config.dataset.i18nPleaseSaveFlowGroupBeforeRealized,
            pleaseSaveFlowGroupBeforeRecurring: config.dataset.i18nPleaseSaveFlowGroupBeforeRecurring,
            pleaseSaveTransactionBeforeFixed: config.dataset.i18nPleaseSaveTransactionBeforeFixed,
            realized: config.dataset.i18nRealized,
            notRealized: config.dataset.i18nNotRealized,
            recurring: config.dataset.i18nRecurring,
            notRecurring: config.dataset.i18nNotRecurring,
            transactionMarkedFixed: config.dataset.i18nTransactionMarkedFixed,
            transactionNotFixed: config.dataset.i18nTransactionNotFixed,
            deletionWarning: config.dataset.i18nDeletionWarning,
            confirmDelete: config.dataset.i18nConfirmDelete,
            flowGroupDeleted: config.dataset.i18nFlowGroupDeleted,
            errorDeletingFlowGroup: config.dataset.i18nErrorDeletingFlowGroup,
            confirmDeleteItem: config.dataset.i18nConfirmDeleteItem,
            descriptionAmountDateRequired: config.dataset.i18nDescriptionAmountDateRequired,
            descriptionRequired: config.dataset.i18nDescriptionRequired,
            duplicateName: config.dataset.i18nDuplicateName,
            anotherUser: config.dataset.i18nAnotherUser,
            flowGroupDeletedByUser: config.dataset.i18nFlowGroupDeletedByUser,
            flowGroupDeletedTitle: config.dataset.i18nFlowGroupDeletedTitle,
            flowGroupDeletedSuccess: config.dataset.i18nFlowGroupDeletedSuccess,
            ok: config.dataset.i18nOk,
            networkErrorSavingOrder: config.dataset.i18nNetworkErrorSavingOrder
        }
    };

    console.log('[FlowGroup] Config loaded:', window.FLOWGROUP_CONFIG);
    console.log('[FlowGroup] Currency Symbol:', window.FLOWGROUP_CONFIG.currencySymbol);
    
    console.log('[FlowGroup] Config loaded:', window.FLOWGROUP_CONFIG);
    console.log('[FlowGroup] Currency Symbol:', window.FLOWGROUP_CONFIG.currencySymbol);

    // Get CSRF token
    const csrftoken = getCookie('csrftoken');
    window.FLOWGROUP_CSRF = csrftoken;

    // Initialize event listeners
    initCheckboxHandlers();
    initializeDragAndDrop();
    initializeNewItemToggle();

    // Negative values are formatted server-side by the format_money filter.

    // Check if bill is locked (closed or paid) and block fields accordingly
    if (window.FLOWGROUP_CONFIG.isBillLocked) {
        blockAllFields(true);
        console.log('[DOMContentLoaded] Bill is locked, fields blocked');
    }

    // Helper to capture cursor state before any modification
    const captureBeforeState = (input) => {
        input.setAttribute('data-before-cursor', input.selectionStart.toString());
        input.setAttribute('data-before-value', input.value);
    };

    // Capture state on keydown (fires before value changes)
    _onDoc('keydown', function(event) {
        if (event.target && typeof event.target.matches === 'function' && event.target.matches('input[data-field="amount"]')) {
            captureBeforeState(event.target);

            // Handle negative sign - ONLY allowed for Credit Card FlowGroups
            if (event.key === '-') {
                // Block negative sign for non-CreditCard FlowGroups
                if (!window.FLOWGROUP_CONFIG.isCreditCard) {
                    console.log('[FlowGroup] Negative sign blocked - not a Credit Card FlowGroup');
                    event.preventDefault();
                    return;
                }

                // Credit Card FlowGroups can have negative values (refunds)
                const input = event.target;
                const currentValue = input.value;

                // Check if current value has negative sign
                const hasNegativeSign = currentValue.startsWith('-');

                // Toggle negative sign or make it negative
                if (hasNegativeSign) {
                    // Remove negative sign - make value positive
                    input.value = currentValue.substring(1);
                } else {
                    // Add negative sign - make value negative
                    input.value = '-' + currentValue;
                }

                // Prevent default since we manually set the value
                event.preventDefault();

                // Trigger input event to apply money mask
                const inputEvent = new Event('input', { bubbles: true });
                input.dispatchEvent(inputEvent);

                // Move cursor to end after the change
                setTimeout(() => {
                    input.setSelectionRange(input.value.length, input.value.length);
                }, 0);

                return;
            }
        }
    });

    // Capture state on touchstart (for mobile touch before keyboard input)
    _onDoc('touchstart', function(event) {
        if (event.target && typeof event.target.matches === 'function' && event.target.matches('input[data-field="amount"]')) {
            captureBeforeState(event.target);
        }
    }, { passive: true });

    // Add money mask to all amount fields using event delegation
    _onDoc('input', function(event) {
        if (event.target && typeof event.target.matches === 'function' && event.target.matches('input[data-field="amount"]')) {
            applyMoneyMask(event, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator);
        }
    });

    // Cursor positioned to the right only on first click/focus
    _onDoc('focus', function(event) {
        if (event.target && typeof event.target.matches === 'function' && event.target.matches('input[data-field="amount"]')) {
            // Capture state on focus
            captureBeforeState(event.target);

            if (!event.target.hasAttribute('data-first-focus-done')) {
                event.target.setAttribute('data-first-focus-done', 'true');
                setTimeout(function() {
                    event.target.setSelectionRange(event.target.value.length, event.target.value.length);
                    // Update before state after focus positioning
                    captureBeforeState(event.target);
                }, 0);
            }
        }
    }, true);

    // Reset flags when field loses focus
    _onDoc('blur', function(event) {
        if (event.target && typeof event.target.matches === 'function' && event.target.matches('input[data-field="amount"]')) {
            event.target.removeAttribute('data-first-focus-done');
        }
    }, true);

    // Initialize existing amount fields with money mask on page load
    document.querySelectorAll('input[data-field="amount"]').forEach(function(input) {
        if (input.value && input.value.trim() !== '') {
            let raw;
            if (input.dataset.rawDecimal === 'true') {
                // Server rendered unlocalized dot-decimal value (e.g. FlowGroupForm budgeted_amount "2224.00")
                raw = input.value.trim();
                delete input.dataset.rawDecimal;
            } else {
                // Use parseLocaleNumber to parse locale-formatted values
                raw = parseLocaleNumber(input.value, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator);
            }
            let num = parseFloat(raw);
            if (!isNaN(num)) {
                input.value = formatAmountForInput(raw, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator);
            } else {
                input.value = '0' + window.FLOWGROUP_CONFIG.decimalSeparator + '00';
            }
        } else {
            if (input.dataset.rawDecimal === 'true') {
                delete input.dataset.rawDecimal;
            }
            input.value = '0' + window.FLOWGROUP_CONFIG.decimalSeparator + '00';
        }
    });

    // Initialize calculator for amount fields
    if (window.FinancesCalculator) {
        window.FinancesCalculator.init('input[data-field="amount"]');
        console.log('[FlowGroup] Calculator initialized');
    }

    // Prevent Enter key from submitting form in item input fields
    const flowGroupForm = document.getElementById('flow-group-form');
    if (flowGroupForm) {
        flowGroupForm.addEventListener('keydown', function(event) {
            if (event.key === 'Enter') {
                const target = event.target;
                // Check if Enter was pressed in an item input field (not in the main form fields)
                if (target.matches('input[data-field], select[data-field]')) {
                    console.log('[FlowGroup] Enter key pressed in item field, preventing form submission');
                    event.preventDefault();
                    return false;
                }
            }
        });
    }

    // Note: [data-action] clicks are handled centrally by event_delegation.js
    // to prevent duplicate handler execution on FlowGroup pages.
}

// Utility for getting CSRF token
// getCookie - using utils.js

// Handle Kids checkbox change
function handleKidsChange() {
    const kidsCheckbox = document.getElementById('id_is_kids_group');
    const sharedCheckbox = document.getElementById('id_is_shared');
    const childrenContainer = document.getElementById('children-selection-container');
    const membersContainer = document.getElementById('members-selection-container');

    if (kidsCheckbox.checked) {
        sharedCheckbox.checked = true;
        sharedCheckbox.disabled = true;
        childrenContainer.style.display = 'flex';
        membersContainer.style.display = 'none';
    } else {
        sharedCheckbox.disabled = false;
        childrenContainer.style.display = 'none';
        if (sharedCheckbox.checked) {
            membersContainer.style.display = 'flex';
        }
    }
}

// Handle Shared checkbox change
function handleSharedChange() {
    const sharedCheckbox = document.getElementById('id_is_shared');
    const kidsCheckbox = document.getElementById('id_is_kids_group');
    const membersContainer = document.getElementById('members-selection-container');

    if (sharedCheckbox.checked && !kidsCheckbox.checked) {
        membersContainer.style.display = 'flex';
    } else {
        membersContainer.style.display = 'none';
    }
}

// Handle Credit Card checkbox change
function handleCreditCardChange() {
    const cc = document.getElementById('id_is_credit_card');
    const amz = document.getElementById('id_is_amazon');
    if (cc && cc.checked && amz) {
        amz.checked = false;
    }
}

// Handle Amazon FlowGroup checkbox change (mutually exclusive with CC, Kids, Investment)
window.handleAmazonChange = function() {
    const amz = document.getElementById('id_is_amazon');
    if (!amz || !amz.checked) return;
    const kids = document.getElementById('id_is_kids_group');
    const inv = document.getElementById('id_is_investment');
    const cc = document.getElementById('id_is_credit_card');
    const linkedContainer = document.getElementById('linked-card-container');
    if (kids && kids.checked) {
        kids.checked = false;
        handleKidsChange();
    }
    if (inv) inv.checked = false;
    if (cc) cc.checked = false;
    if (linkedContainer) {
        linkedContainer.classList.add('hidden');
        linkedContainer.style.display = 'none';
    }
};

function initCheckboxHandlers() {
    const kidsCheckbox = document.getElementById('id_is_kids_group');
    const sharedCheckbox = document.getElementById('id_is_shared');
    const creditCardCheckbox = document.getElementById('id_is_credit_card');
    const amazonCheckbox = document.getElementById('id_is_amazon');

    if (kidsCheckbox) {
        kidsCheckbox.addEventListener('change', function() {
            if (kidsCheckbox.checked && amazonCheckbox) amazonCheckbox.checked = false;
            handleKidsChange();
        });
        handleKidsChange(); // Initialize on page load
    }

    if (sharedCheckbox) {
        sharedCheckbox.addEventListener('change', handleSharedChange);
    }

    if (creditCardCheckbox) {
        creditCardCheckbox.addEventListener('change', handleCreditCardChange);
    }

    if (amazonCheckbox) {
        amazonCheckbox.addEventListener('change', window.handleAmazonChange);
    }

    const invCheckbox = document.getElementById('id_is_investment');
    if (invCheckbox) {
        invCheckbox.addEventListener('change', function() {
            if (invCheckbox.checked && amazonCheckbox) amazonCheckbox.checked = false;
        });
    }
}

// Function to toggle Kids Group realized status (Parents/Admins only)
window.toggleKidsGroupRealized = function(currentStatus) {
    const flowGroupId = document.getElementById('flow-group-form').getAttribute('data-flow-group-id');

    if (flowGroupId === 'NEW') {
        alert(window.FLOWGROUP_CONFIG.i18n.pleaseSaveFlowGroupBeforeRealized);
        return;
    }

    const newStatus = !currentStatus;

    fetch(window.FLOWGROUP_CONFIG.urls.toggleKidsGroupRealized, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': window.FLOWGROUP_CSRF,
            'X-Requested-With': 'XMLHttpRequest'
        },
        body: JSON.stringify({
            'flow_group_id': flowGroupId,
            'realized': newStatus
        })
    })
    .then(response => response.json())
    .then(data => {
        if (data.status === 'success') {
            const toggleBtn = document.querySelector('.kids-group-realized-toggle');
            const toggleCircle = toggleBtn.querySelector('span');
            const statusText = toggleBtn.parentElement.querySelector('.text-xs');

            if (data.realized) {
                toggleBtn.classList.remove('bg-gray-300', 'dark:bg-gray-600');
                toggleBtn.classList.add('bg-green-500');
                toggleCircle.classList.add('translate-x-5');
                statusText.textContent = window.FLOWGROUP_CONFIG.i18n.markedAsGiven;
                toggleBtn.setAttribute('data-action', 'toggle-kids-realized');
                toggleBtn.setAttribute('data-current-state', 'true');
            } else {
                toggleBtn.classList.remove('bg-green-500');
                toggleBtn.classList.add('bg-gray-300', 'dark:bg-gray-600');
                toggleCircle.classList.remove('translate-x-5');
                statusText.textContent = window.FLOWGROUP_CONFIG.i18n.notGivenYet;
                toggleBtn.setAttribute('data-action', 'toggle-kids-realized');
                toggleBtn.setAttribute('data-current-state', 'false');
            }

            showSuccessMessage(data.realized ? window.FLOWGROUP_CONFIG.i18n.budgetMarkedAsGiven : window.FLOWGROUP_CONFIG.i18n.budgetMarkedAsNotGiven);
        } else {
            alert(window.FLOWGROUP_CONFIG.i18n.errorUpdatingStatus + ' ' + data.error);
        }
    })
    .catch(error => {
        console.error('Fetch Error:', error);
        alert(window.FLOWGROUP_CONFIG.i18n.networkError);
    });
};

// Function to toggle FlowGroup recurring status (Parents/Admins only)
window.toggleFlowGroupRecurring = function() {
    const flowGroupId = document.getElementById('flow-group-form').getAttribute('data-flow-group-id');

    if (flowGroupId === 'NEW') {
        alert(window.FLOWGROUP_CONFIG.i18n.pleaseSaveFlowGroupBeforeRecurring);
        return;
    }

    fetch(window.FLOWGROUP_CONFIG.urls.toggleFlowgroupRecurring, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': window.FLOWGROUP_CSRF,
            'X-Requested-With': 'XMLHttpRequest'
        },
        body: JSON.stringify({
            'flow_group_id': flowGroupId
        })
    })
    .then(response => response.json())
    .then(data => {
        if (data.status === 'success') {
            const recurringBtn = document.getElementById('recurring-btn');
            const recurringBtnMobile = document.getElementById('recurring-btn-mobile');

            if (recurringBtn) {
                const iconContainer = recurringBtn.querySelector('span:last-child');
                if (data.is_recurring) {
                    recurringBtn.classList.remove('bg-blue-600/30', 'text-blue-600', 'dark:text-blue-400', 'hover:bg-blue-600/50');
                    recurringBtn.classList.add('bg-blue-600', 'text-white', 'hover:bg-blue-700');
                    iconContainer.classList.remove('bg-blue-700/50');
                    iconContainer.classList.add('bg-blue-800');
                } else {
                    recurringBtn.classList.remove('bg-blue-600', 'text-white', 'hover:bg-blue-700');
                    recurringBtn.classList.add('bg-blue-600/30', 'text-blue-600', 'dark:text-blue-400', 'hover:bg-blue-600/50');
                    iconContainer.classList.remove('bg-blue-800');
                    iconContainer.classList.add('bg-blue-700/50');
                }
            }

            if (recurringBtnMobile) {
                const iconContainerMobile = recurringBtnMobile.querySelector('span:last-child');
                if (data.is_recurring) {
                    recurringBtnMobile.classList.remove('bg-blue-600/30', 'text-blue-600', 'dark:text-blue-400', 'hover:bg-blue-600/50');
                    recurringBtnMobile.classList.add('bg-blue-600', 'text-white', 'hover:bg-blue-700');
                    iconContainerMobile.classList.remove('bg-blue-700/50');
                    iconContainerMobile.classList.add('bg-blue-800');
                } else {
                    recurringBtnMobile.classList.remove('bg-blue-600', 'text-white', 'hover:bg-blue-700');
                    recurringBtnMobile.classList.add('bg-blue-600/30', 'text-blue-600', 'dark:text-blue-400', 'hover:bg-blue-600/50');
                    iconContainerMobile.classList.remove('bg-blue-800');
                    iconContainerMobile.classList.add('bg-blue-700/50');
                }
            }

            showSuccessMessage(data.is_recurring ? window.FLOWGROUP_CONFIG.i18n.groupMarkedRecurring : window.FLOWGROUP_CONFIG.i18n.groupNotRecurring);
        } else {
            alert(window.FLOWGROUP_CONFIG.i18n.errorUpdatingRecurring + ' ' + data.error);
        }
    })
    .catch(error => {
        console.error('Fetch Error:', error);
        alert(window.FLOWGROUP_CONFIG.i18n.networkError);
    });
};

// Function to toggle Credit Card closed status (Parents/Admins only)
window.toggleCreditCardClosed = function(currentStatus) {
    const flowGroupId = document.getElementById('flow-group-form').getAttribute('data-flow-group-id');

    if (flowGroupId === 'NEW') {
        alert(window.FLOWGROUP_CONFIG.i18n.pleaseSaveFlowGroupBeforeClosed);
        return;
    }

    const newStatus = !currentStatus;

    fetch(window.FLOWGROUP_CONFIG.urls.toggleCreditCardClosed, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': window.FLOWGROUP_CSRF,
            'X-Requested-With': 'XMLHttpRequest'
        },
        body: JSON.stringify({
            'flow_group_id': flowGroupId,
            'closed': newStatus
        })
    })
    .then(response => response.json())
    .then(data => {
        if (data.status === 'success') {
            const closedBtn = document.getElementById('closed-btn');
            const closedBtnMobile = document.getElementById('closed-btn-mobile');

            if (data.closed) {
                if (closedBtn) {
                    const iconContainer = closedBtn.querySelector('span:last-child');
                    closedBtn.style.backgroundColor = '#dc2626';
                    closedBtn.style.color = 'white';
                    closedBtn.style.border = 'none';
                    iconContainer.style.backgroundColor = '#991b1b';
                    closedBtn.setAttribute('data-action', 'toggle-creditcard-closed');
                    closedBtn.setAttribute('data-current-state', 'true');
                }

                if (closedBtnMobile) {
                    const iconContainerMobile = closedBtnMobile.querySelector('span:last-child');
                    closedBtnMobile.style.backgroundColor = '#dc2626';
                    closedBtnMobile.style.color = 'white';
                    closedBtnMobile.style.border = 'none';
                    iconContainerMobile.style.backgroundColor = '#991b1b';
                    closedBtnMobile.setAttribute('data-action', 'toggle-creditcard-closed');
                    closedBtnMobile.setAttribute('data-current-state', 'true');
                }

                // Update all transaction toggles to realized=true
                const tbody = document.getElementById('expense-items-body');
                console.log('[Credit Card Toggle] Looking for tbody:', tbody);
                if (tbody) {
                    const rows = tbody.querySelectorAll('tr[id^="item-"]');
                    console.log('[Credit Card Toggle] Found rows:', rows.length);
                    rows.forEach(row => {
                        const itemId = row.id.replace('item-', '');
                        console.log('[Credit Card Toggle] Processing item:', itemId);
                        if (itemId !== 'NEW') {
                            row.setAttribute('data-realized', 'true');

                            const itemToggle = row.querySelector('.realized-toggle');
                            console.log('[Credit Card Toggle] Found toggle for item', itemId, ':', itemToggle);
                            if (itemToggle) {
                                const itemToggleCircle = itemToggle.querySelector('span');
                                console.log('[Credit Card Toggle] Found toggle circle:', itemToggleCircle);

                                itemToggle.classList.remove('bg-gray-300', 'dark:bg-gray-600');
                                itemToggle.classList.add('bg-green-500');

                                if (itemToggleCircle) {
                                    itemToggleCircle.classList.add('translate-x-4');
                                }

                                itemToggle.setAttribute('data-toggle', 'realized');
                                itemToggle.setAttribute('data-item-id', 'item-' + itemId);
                                itemToggle.setAttribute('data-current-state', 'true');
                            }

                            row.classList.remove('row-not-realized');
                            row.classList.add('row-realized');
                        }
                    });
                } else {
                    console.error('[Credit Card Toggle] tbody not found!');
                }

                // Update budget field with actual total from backend
                const budgetInput = document.querySelector('input[name="budgeted_amount"]');
                if (budgetInput && data.budget !== undefined && data.budget !== null) {
                    const thousandSep = window.FLOWGROUP_CONFIG.thousandSeparator;
                    const decimalSep = window.FLOWGROUP_CONFIG.decimalSeparator;
                    const rawBudget = parseLocaleNumber(String(data.budget), thousandSep, decimalSep);
                    budgetInput.value = formatAmountForInput(rawBudget, thousandSep, decimalSep);
                    console.log('[Credit Card Toggle] Updated budget to:', budgetInput.value);
                }

                // Update summary section
                updateSummary(data.budget, data.total_realized);

                // Block all fields and reveal Edit Bill button
                window.FLOWGROUP_CONFIG.isClosed = true;
                if (typeof window.setBillLockedState === 'function') {
                    window.setBillLockedState(true);
                } else {
                    window.FLOWGROUP_CONFIG.isBillLocked = true;
                    window.FLOWGROUP_CONFIG.isEditingClosedBill = false;
                    blockAllFields(true);
                }

                showSuccessMessage(window.FLOWGROUP_CONFIG.i18n.billMarkedClosed + ' - ' + data.total_items + ' ' + window.FLOWGROUP_CONFIG.i18n.itemsMarkedRealized);
            } else {
                if (closedBtn) {
                    const iconContainer = closedBtn.querySelector('span:last-child');
                    closedBtn.style.backgroundColor = '';
                    closedBtn.style.color = '';
                    closedBtn.style.border = '';
                    iconContainer.style.backgroundColor = '';
                    closedBtn.setAttribute('data-action', 'toggle-creditcard-closed');
                    closedBtn.setAttribute('data-current-state', 'false');
                }

                if (closedBtnMobile) {
                    const iconContainerMobile = closedBtnMobile.querySelector('span:last-child');
                    closedBtnMobile.style.backgroundColor = '';
                    closedBtnMobile.style.color = '';
                    closedBtnMobile.style.border = '';
                    iconContainerMobile.style.backgroundColor = '';
                    closedBtnMobile.setAttribute('data-action', 'toggle-creditcard-closed');
                    closedBtnMobile.setAttribute('data-current-state', 'false');
                }

                // Unblock all fields and hide Edit Bill button
                window.FLOWGROUP_CONFIG.isClosed = false;
                if (typeof window.setBillLockedState === 'function') {
                    window.setBillLockedState(false);
                } else {
                    window.FLOWGROUP_CONFIG.isBillLocked = false;
                    window.FLOWGROUP_CONFIG.isEditingClosedBill = false;
                    blockAllFields(false);
                }

                showSuccessMessage(window.FLOWGROUP_CONFIG.i18n.billMarkedNotClosed);
            }
        } else {
            alert(window.FLOWGROUP_CONFIG.i18n.errorUpdatingStatus + ' ' + data.error);
        }
    })
    .catch(error => {
        console.error('Fetch Error:', error);
        alert(window.FLOWGROUP_CONFIG.i18n.networkError);
    });
};

function createEditClosedBillButton(id) {
    const i18n = (window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.i18n) || {};
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = id;
    btn.setAttribute('data-action', 'toggle-edit-closed-bill');
    btn.setAttribute('data-editing', 'false');
    btn.className = 'inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-sm font-medium border border-amber-600 bg-transparent text-amber-700 dark:text-amber-400 hover:bg-amber-50 dark:hover:bg-amber-900/20 transition-all duration-200';
    btn.title = i18n.editBillTitle || 'Unlock this closed or paid bill to make corrections';
    btn.innerHTML = '<span class="material-symbols-outlined text-lg">edit</span><span class="edit-bill-label"></span>';
    btn.querySelector('.edit-bill-label').textContent = i18n.editBill || 'Edit Bill';
    return btn;
}

window.setBillLockedState = function(locked) {
    if (!window.FLOWGROUP_CONFIG) return;
    const isLocked = !!locked;
    window.FLOWGROUP_CONFIG.isBillLocked = isLocked;
    window.FLOWGROUP_CONFIG.isEditingClosedBill = false;

    if (!isLocked) {
        const allowInput = document.getElementById('id_allow_closed_edit');
        if (allowInput) allowInput.value = '0';
        const banner = document.getElementById('editing-closed-bill-banner');
        if (banner) banner.classList.add('hidden');
        const lockedBanner = document.getElementById('closed-bill-locked-banner');
        if (lockedBanner) lockedBanner.classList.add('hidden');
        ['edit-closed-bill-btn', 'edit-closed-bill-btn-mobile'].forEach(function (id) {
            const btn = document.getElementById(id);
            if (btn) btn.remove();
        });
        blockAllFields(false);
        return;
    }

    if (window.FLOWGROUP_CONFIG.canEditClosedBill) {
        if (!document.getElementById('edit-closed-bill-btn')) {
            const anchor = document.getElementById('closed-btn') ||
                document.getElementById('card-paid-bills-container') ||
                document.getElementById('pay-bill-btn');
            if (anchor) {
                anchor.insertAdjacentElement('afterend', createEditClosedBillButton('edit-closed-bill-btn'));
            }
        }
        if (!document.getElementById('edit-closed-bill-btn-mobile')) {
            const mobileAnchor = document.getElementById('closed-btn-mobile') ||
                document.getElementById('card-paid-bills-container-mobile') ||
                document.getElementById('pay-bill-btn-mobile');
            if (mobileAnchor) {
                mobileAnchor.insertAdjacentElement('afterend', createEditClosedBillButton('edit-closed-bill-btn-mobile'));
            }
        }
    }
    window.syncEditClosedBillUI(false);
    blockAllFields(true);
};

window.syncEditClosedBillUI = function(editing) {
    const allowInput = document.getElementById('id_allow_closed_edit');
    if (allowInput) allowInput.value = editing ? '1' : '0';

    const banner = document.getElementById('editing-closed-bill-banner');
    if (banner) banner.classList.toggle('hidden', !editing);

    const lockedBanner = document.getElementById('closed-bill-locked-banner');
    if (lockedBanner) {
        const isLocked = !!(window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.isBillLocked);
        lockedBanner.classList.toggle('hidden', !(isLocked && !editing));
    }

    const i18n = (window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.i18n) || {};
    ['edit-closed-bill-btn', 'edit-closed-bill-btn-mobile'].forEach(function (id) {
        const btn = document.getElementById(id);
        if (!btn) return;
        btn.setAttribute('data-editing', editing ? 'true' : 'false');
        const icon = btn.querySelector('.material-symbols-outlined');
        const label = btn.querySelector('.edit-bill-label');
        if (editing) {
            btn.classList.remove('bg-transparent', 'text-amber-700', 'dark:text-amber-400', 'hover:bg-amber-50', 'dark:hover:bg-amber-900/20');
            btn.classList.add('bg-amber-600', 'text-white', 'hover:bg-amber-700');
            if (icon) icon.textContent = 'lock';
            if (label) label.textContent = i18n.lockBill || 'Lock Bill';
        } else {
            btn.classList.remove('bg-amber-600', 'text-white', 'hover:bg-amber-700');
            btn.classList.add('bg-transparent', 'text-amber-700', 'dark:text-amber-400', 'hover:bg-amber-50', 'dark:hover:bg-amber-900/20');
            if (icon) icon.textContent = 'edit';
            if (label) label.textContent = i18n.editBill || 'Edit Bill';
        }
    });
};

window.toggleEditClosedBill = function() {
    if (!window.FLOWGROUP_CONFIG) return;
    const nextEditing = !window.FLOWGROUP_CONFIG.isEditingClosedBill;
    window.FLOWGROUP_CONFIG.isEditingClosedBill = nextEditing;
    blockAllFields(!nextEditing);
    window.syncEditClosedBillUI(nextEditing);
};

function getDefaultNewItemDate() {
    const today = getTodayInUserTimezone();
    const cfg = window.FLOWGROUP_CONFIG || {};
    if (cfg.isCardView && cfg.isBillLocked) {
        if (cfg.isEditingClosedBill) {
            return cfg.cardEditDefaultDate || (
                cfg.cardClosingDate && today > cfg.cardClosingDate
                    ? cfg.cardClosingDate
                    : (cfg.defaultDate || today)
            );
        }
        if (cfg.canAddNextBill &&
            cfg.cardNextBillDefaultDate &&
            cfg.cardClosingDate &&
            today <= cfg.cardClosingDate) {
            return cfg.cardNextBillDefaultDate;
        }
    } else if (cfg.isBillLocked && cfg.isEditingClosedBill && cfg.defaultDate) {
        return cfg.defaultDate;
    }
    return today;
}

function setNewItemTemplateDate(templateRow) {
    if (!templateRow) return;
    const dateInput = templateRow.querySelector('input[data-field="date"]');
    if (!dateInput) return;
    const defaultDate = getDefaultNewItemDate();
    dateInput.value = defaultDate;
    const displayDate = (typeof formatDateOnlyShort === 'function')
        ? formatDateOnlyShort(defaultDate)
        : String(defaultDate).slice(0, 10);
    dateInput.setAttribute('data-display-value', displayDate);
}

// Function to block/unblock all fields when bill is closed/opened
function blockAllFields(shouldBlock) {
    console.log('[Block Fields] shouldBlock:', shouldBlock);

    const budgetInput = document.querySelector('input[name="budgeted_amount"]');
    if (budgetInput) {
        budgetInput.disabled = shouldBlock;
        if (shouldBlock) {
            budgetInput.style.backgroundColor = '#f3f4f6';
            budgetInput.style.color = '#9ca3af';
            budgetInput.style.cursor = 'not-allowed';
        } else {
            budgetInput.style.backgroundColor = '';
            budgetInput.style.color = '';
            budgetInput.style.cursor = '';
        }
    }

    const nameInput = document.querySelector('input[name="name"]');
    if (nameInput) {
        nameInput.disabled = shouldBlock;
        if (shouldBlock) {
            nameInput.style.backgroundColor = '#f3f4f6';
            nameInput.style.color = '#9ca3af';
            nameInput.style.cursor = 'not-allowed';
        } else {
            nameInput.style.backgroundColor = '';
            nameInput.style.color = '';
            nameInput.style.cursor = '';
        }
    }

    // Bug 3.1 (v1.8.0): due day of a closed bill is locked on the detail page
    const dueDayInput = document.querySelector('input[name="due_day"]');
    if (dueDayInput) {
        dueDayInput.disabled = shouldBlock;
        if (shouldBlock) {
            dueDayInput.style.backgroundColor = '#f3f4f6';
            dueDayInput.style.color = '#9ca3af';
            dueDayInput.style.cursor = 'not-allowed';
        } else {
            dueDayInput.style.backgroundColor = '';
            dueDayInput.style.color = '';
            dueDayInput.style.cursor = '';
        }
    }

    const closingDayBtn = document.getElementById('closing-day-picker-btn');
    if (closingDayBtn) {
        closingDayBtn.disabled = shouldBlock;
        closingDayBtn.classList.toggle('opacity-60', shouldBlock);
        closingDayBtn.classList.toggle('cursor-not-allowed', shouldBlock);
        closingDayBtn.classList.toggle('bg-gray-100', shouldBlock);
        closingDayBtn.classList.toggle('dark:bg-gray-700/60', shouldBlock);
        closingDayBtn.classList.toggle('cursor-pointer', !shouldBlock);
    }

    const tbody = document.getElementById('expense-items-body');
    if (tbody) {
        const rows = tbody.querySelectorAll('tr[id^="item-"]');
        console.log('[Block Fields] Found rows:', rows.length);

        rows.forEach(row => {
            const itemId = row.id.replace('item-', '');
            if (itemId !== 'NEW' && itemId !== 'new-item-template') {
                const isReadonlyLinked = row.getAttribute('data-readonly') === 'true';
                const rowLocked = shouldBlock && row.getAttribute('data-bill-bucket') !== 'next';
                console.log('[Block Fields] Processing row:', itemId, 'rowLocked:', rowLocked);

                if (!isReadonlyLinked) {
                    row.classList.toggle('row-bill-locked', rowLocked);
                    if (rowLocked && row.getAttribute('data-mode') === 'edit' && typeof window.cancelEdit === 'function') {
                        window.cancelEdit(row.id);
                    }
                }

                if (!isReadonlyLinked) {
                    const allInputs = row.querySelectorAll('input, select');
                    allInputs.forEach(input => {
                        input.disabled = rowLocked;
                        if (rowLocked) {
                            input.style.backgroundColor = '#f3f4f6';
                            input.style.color = '#9ca3af';
                            input.style.cursor = 'not-allowed';
                            input.style.opacity = '0.6';
                        } else {
                            input.style.backgroundColor = '';
                            input.style.color = '';
                            input.style.cursor = '';
                            input.style.opacity = '';
                        }
                    });
                }

                const realizedToggle = row.querySelector('.realized-toggle');
                if (realizedToggle) {
                    if (rowLocked) {
                        realizedToggle.style.opacity = '0.4';
                        realizedToggle.style.cursor = 'not-allowed';
                        realizedToggle.style.pointerEvents = 'none';
                    } else {
                        realizedToggle.style.opacity = '';
                        realizedToggle.style.cursor = 'pointer';
                        realizedToggle.style.pointerEvents = '';
                    }
                }

                const fixedToggle = row.querySelector('.fixed-toggle-btn');
                if (fixedToggle) {
                    fixedToggle.disabled = rowLocked;
                    if (rowLocked) {
                        fixedToggle.style.opacity = '0.4';
                        fixedToggle.style.cursor = 'not-allowed';
                        fixedToggle.style.pointerEvents = 'none';
                    } else {
                        fixedToggle.style.opacity = '';
                        fixedToggle.style.cursor = '';
                        fixedToggle.style.pointerEvents = '';
                    }
                }

                const actionButtons = row.querySelectorAll('[data-action]');
                actionButtons.forEach(btn => {
                    btn.disabled = rowLocked;
                    if (btn.classList.contains('edit-save-icon')) {
                        btn.style.display = (!rowLocked && row.getAttribute('data-mode') === 'edit') ? 'inline-block' : 'none';
                    } else if (rowLocked) {
                        btn.style.display = 'none';
                    } else {
                        btn.style.display = '';
                    }
                    if (rowLocked) {
                        btn.style.opacity = '0.3';
                        btn.style.cursor = 'not-allowed';
                        btn.style.pointerEvents = 'none';
                    } else {
                        btn.style.opacity = '';
                        btn.style.cursor = '';
                        btn.style.pointerEvents = '';
                    }
                });

                if (!isReadonlyLinked) {
                    const lockedLabel = (window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.i18n && window.FLOWGROUP_CONFIG.i18n.locked) || 'Locked';
                    const dragCell = row.querySelector('.drag-handle-cell');
                    if (dragCell) {
                        const dragHandle = dragCell.querySelector('.drag-handle');
                        let dragLock = dragCell.querySelector('.row-drag-lock-icon');
                        if (rowLocked) {
                            if (dragHandle) dragHandle.style.display = 'none';
                            if (!dragLock) {
                                dragLock = document.createElement('span');
                                dragLock.className = 'material-symbols-outlined text-slate-400 dark:text-slate-500 text-base row-drag-lock-icon';
                                dragLock.textContent = 'lock';
                                dragLock.title = lockedLabel;
                                dragCell.appendChild(dragLock);
                            }
                        } else {
                            if (dragLock) dragLock.remove();
                            if (dragHandle) dragHandle.style.display = '';
                        }
                    }

                    const actionsDisplay = row.querySelector('.actions-display');
                    if (actionsDisplay) {
                        let lockIndicator = actionsDisplay.querySelector('.row-lock-indicator');
                        if (rowLocked) {
                            if (!lockIndicator) {
                                lockIndicator = document.createElement('span');
                                lockIndicator.className = 'row-lock-indicator';
                                lockIndicator.innerHTML = '<span class="material-symbols-outlined text-sm">lock</span><span></span>';
                                lockIndicator.querySelector('span:last-child').textContent = lockedLabel;
                                actionsDisplay.appendChild(lockIndicator);
                            }
                        } else if (lockIndicator) {
                            lockIndicator.remove();
                        }
                    }
                }

                const mobileActions = row.querySelectorAll('.mobile-action-btn');
                mobileActions.forEach(btn => {
                    btn.disabled = rowLocked;
                    if (rowLocked) {
                        btn.style.opacity = '0.3';
                        btn.style.cursor = 'not-allowed';
                        btn.style.pointerEvents = 'none';
                    } else {
                        btn.style.opacity = '';
                        btn.style.cursor = '';
                        btn.style.pointerEvents = '';
                    }
                });

                const mobileFixedBtn = row.querySelector('.mobile-fixed-btn');
                if (mobileFixedBtn) {
                    mobileFixedBtn.disabled = rowLocked;
                    if (rowLocked) {
                        mobileFixedBtn.style.opacity = '0.3';
                        mobileFixedBtn.style.cursor = 'not-allowed';
                        mobileFixedBtn.style.pointerEvents = 'none';
                    } else {
                        mobileFixedBtn.style.opacity = '';
                        mobileFixedBtn.style.cursor = '';
                        mobileFixedBtn.style.pointerEvents = '';
                    }
                }

                if (isReadonlyLinked || rowLocked) {
                    row.setAttribute('draggable', 'false');
                    row.style.cursor = 'default';
                } else {
                    row.setAttribute('draggable', 'true');
                    row.style.cursor = '';
                }
            }
        });

        const allowAddForNextBill = !!(
            shouldBlock &&
            window.FLOWGROUP_CONFIG.isCardView &&
            window.FLOWGROUP_CONFIG.canAddNextBill
        );
        const newItemTemplate = document.getElementById('new-item-template');
        if (newItemTemplate) {
            if (shouldBlock && !allowAddForNextBill) {
                if (!newItemTemplate.classList.contains('hidden') && typeof window.cancelNewRow === 'function') {
                    window.cancelNewRow('new-item-template');
                } else {
                    newItemTemplate.classList.add('hidden');
                    newItemTemplate.style.display = 'none';
                }
            } else {
                newItemTemplate.querySelectorAll('input, select, button').forEach(el => {
                    if (el.classList.contains('fixed-toggle-new')) return;
                    el.disabled = false;
                    el.style.opacity = '';
                    el.style.cursor = '';
                    el.style.pointerEvents = '';
                });
                newItemTemplate.style.display = '';
                if (!newItemTemplate.classList.contains('hidden')) {
                    const descInput = newItemTemplate.querySelector('input[data-field="description"]');
                    if (!descInput || !descInput.value.trim()) {
                        setNewItemTemplateDate(newItemTemplate);
                    }
                }
            }
        }
    }

    const disableAddButtons = shouldBlock && !(
        window.FLOWGROUP_CONFIG.isCardView &&
        window.FLOWGROUP_CONFIG.canAddNextBill
    );
    const addButtons = document.querySelectorAll('[data-action="add-new-row"]');
    addButtons.forEach(btn => {
        btn.disabled = disableAddButtons;
        if (disableAddButtons) {
            btn.style.opacity = '0.3';
            btn.style.cursor = 'not-allowed';
            btn.style.pointerEvents = 'none';
        } else {
            btn.classList.remove('hidden');
            btn.style.display = '';
            btn.style.opacity = '';
            btn.style.cursor = '';
            btn.style.pointerEvents = '';
        }
    });

    console.log('[Block Fields] All fields', shouldBlock ? 'blocked' : 'unblocked');
}
window.blockAllFields = blockAllFields;

// Helper function to show success messages
function showSuccessMessage(message) {
    const messageDiv = document.createElement('div');
    messageDiv.className = 'fixed top-4 right-4 bg-green-500 text-white px-6 py-3 rounded-lg shadow-lg z-50';
    messageDiv.textContent = message;
    document.body.appendChild(messageDiv);

    setTimeout(() => {
        messageDiv.remove();
    }, 3000);
}


// Money mask functions
// Money mask functions - using utils.js (applyMoneyMask, parseLocaleNumber, formatAmountForInput, formatCurrency)

// NOTE: Budget warning is now handled exclusively by backend broadcasts via FlowGroup_realtime.js
// The updateOverbudgetWarningFromBackend() function in FlowGroup_realtime.js handles all budget warning UI updates
// This ensures accurate calculations since backend has the saved data

window.deleteFlowGroup = function() {
    const flowGroupId = document.getElementById('flow-group-form').getAttribute('data-flow-group-id');
    const flowGroupName = document.querySelector('input[name="name"]').value;
    if (flowGroupId === 'NEW') {
        window.location.href = window.FLOWGROUP_CONFIG.urls.dashboard;
        return;
    }
    const esc = (s) => String(s == null ? '' : s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    const confirmMsg = esc(window.FLOWGROUP_CONFIG.i18n.deletionWarning)
        + '<br><br><strong>&quot;' + esc(flowGroupName) + '&quot;</strong><br><br>'
        + esc(window.FLOWGROUP_CONFIG.i18n.confirmDelete);

    // Use GenericModal.confirm (Promise-based)
    window.GenericModal.confirm(
        confirmMsg,
        window.FLOWGROUP_CONFIG.i18n.confirmDelete || 'Confirm Deletion',
        { allowHtml: true }
    ).then(function(confirmed) {
        if (!confirmed) {
            // User cancelled
            return;
        }

        // User confirmed - proceed with deletion
        fetch(window.FLOWGROUP_CONFIG.urls.deleteFlowGroup, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': window.FLOWGROUP_CSRF,
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: JSON.stringify({ 'flow_group_id': flowGroupId })
        })
        .then(response => response.json())
        .then(data => {
            if (data.status === 'success') {
                window.GenericModal.show({
                    title: window.FLOWGROUP_CONFIG.i18n.flowGroupDeletedTitle || 'Success',
                    message: window.FLOWGROUP_CONFIG.i18n.flowGroupDeleted,
                    type: 'success',
                    buttons: [{
                        text: window.FLOWGROUP_CONFIG.i18n.ok || 'OK',
                        primary: true,
                        onClick: function() {
                            console.log('[FlowGroup] Redirecting to Dashboard:', window.FLOWGROUP_CONFIG.urls.dashboard);
                            window.location.href = window.FLOWGROUP_CONFIG.urls.dashboard;
                        }
                    }]
                });
            } else if (data.status === 'deleted_by_other') {
                window.GenericModal.show({
                    title: window.FLOWGROUP_CONFIG.i18n.flowGroupDeletedTitle || 'Notice',
                    message: window.FLOWGROUP_CONFIG.i18n.flowGroupDeletedByUser.replace('{user}', data.deleted_by),
                    type: 'warning',
                    buttons: [{
                        text: window.FLOWGROUP_CONFIG.i18n.ok || 'OK',
                        primary: true,
                        onClick: function() {
                            window.location.href = window.FLOWGROUP_CONFIG.urls.dashboard;
                        }
                    }]
                });
            } else if (data.status === 'not_found') {
                window.GenericModal.show({
                    title: window.FLOWGROUP_CONFIG.i18n.flowGroupDeletedTitle || 'Notice',
                    message: window.FLOWGROUP_CONFIG.i18n.anotherUser,
                    type: 'warning',
                    buttons: [{
                        text: window.FLOWGROUP_CONFIG.i18n.ok || 'OK',
                        primary: true,
                        onClick: function() {
                            window.location.href = window.FLOWGROUP_CONFIG.urls.dashboard;
                        }
                    }]
                });
            } else {
                window.GenericModal.alert(window.FLOWGROUP_CONFIG.i18n.errorDeletingFlowGroup + ' ' + (data.error || ''));
            }
        })
        .catch(error => {
            console.error('Fetch Error:', error);
            window.GenericModal.alert(window.FLOWGROUP_CONFIG.i18n.networkError);
        });
    });
};

async function fetchWithRetry(url, options, maxRetries = 3) {
    let lastError;
    for (let i = 0; i < maxRetries; i++) {
        try {
            const response = await fetch(url, options);
            if (response.ok) { return response; }
            lastError = new Error(`HTTP ${response.status}`);
        } catch (error) {
            lastError = error;
        }
        if (i < maxRetries - 1) {
            await new Promise(resolve => setTimeout(resolve, Math.pow(2, i) * 1000));
        }
    }
    throw lastError;
}

window.toggleRealized = function(rowId, currentStatus) {
    const row = document.getElementById(rowId);
    if (!row) return;
    if (row.classList.contains('row-bill-locked') || row.getAttribute('data-readonly') === 'true') return;
    const transactionId = row.getAttribute('data-item-id');
    if (transactionId === 'NEW') return;

    // If currentStatus not provided, get it from data attribute
    if (currentStatus === undefined) {
        currentStatus = row.getAttribute('data-realized') === 'true';
    }

    const newStatus = !currentStatus;

    // Get other field values from display mode
    const description = (row.querySelector('.cell-description-display')?.textContent ||
                       row.querySelector('input[data-field="description"]')?.value || '').trim();

    // Get amount from edit input - send locale-formatted value directly
    // Backend handles both standard and locale format via normalize_decimal_input
    const amountInput = row.querySelector('input[data-field="amount"]');
    const amountText = amountInput ? amountInput.value : '0';

    // Get date from the hidden input (edit mode) which has the correct YYYY-MM-DD format
    const dateInput = row.querySelector('input[data-field="date"]');
    const dateText = dateInput ? dateInput.value : '';

    const memberSelect = row.querySelector('select[data-field="member_id"]');
    const memberId = memberSelect ? memberSelect.value : '';

    const isFixed = row.getAttribute('data-fixed') === 'true';

    const data = {
        'flow_group_id': document.getElementById('flow-group-form').getAttribute('data-flow-group-id'),
        'transaction_id': transactionId,
        'description': description,
        'amount': amountText,
        'date': dateText,
        'member_id': memberId,
        'realized': newStatus,
        'is_fixed': isFixed,
        'allow_closed_edit': !!(window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.isEditingClosedBill),
    };

    fetch(window.FLOWGROUP_CONFIG.urls.saveFlowItem, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': window.FLOWGROUP_CSRF,
            'X-Requested-With': 'XMLHttpRequest'
        },
        body: JSON.stringify(data)
    })
    .then(response => response.json())
    .then(data => {
        if (data.status === 'success') {
            // Update data attributes
            row.setAttribute('data-realized', data.realized ? 'true' : 'false');
            row.setAttribute('data-amount', data.amount);

            // Update toggle visual state
            const toggleBtn = row.querySelector('.realized-toggle');
            if (toggleBtn) {
                const toggleCircle = toggleBtn.querySelector('span');

                if (data.realized) {
                    toggleBtn.classList.remove('bg-gray-300', 'dark:bg-gray-600');
                    toggleBtn.classList.add('bg-green-500');
                    if (toggleCircle) toggleCircle.classList.add('translate-x-4');
                    row.classList.remove('row-not-realized');
                    row.classList.add('row-realized');
                } else {
                    toggleBtn.classList.remove('bg-green-500');
                    toggleBtn.classList.add('bg-gray-300', 'dark:bg-gray-600');
                    if (toggleCircle) toggleCircle.classList.remove('translate-x-4');
                    row.classList.remove('row-realized');
                    row.classList.add('row-not-realized');
                }

                toggleBtn.setAttribute('data-toggle', 'realized');
                toggleBtn.setAttribute('data-item-id', rowId);
                toggleBtn.setAttribute('data-current-state', data.realized ? 'true' : 'false');
            }

            // Reset mobile swipe position
            row.style.transform = 'translateX(0)';
            row.classList.remove('actions-revealed', 'fixed-revealed');

            // Update summary
            updateSummary();
        } else {
            alert(window.FLOWGROUP_CONFIG.i18n.errorUpdatingStatus + ': ' + data.error);
        }
    })
    .catch(error => {
        console.error('Fetch Error:', error);
        alert(window.FLOWGROUP_CONFIG.i18n.networkError);
    });
};

function renderRecurrenceBadge(row, isFixed, recCurrent, recTotal) {
    if (!row) return;
    const total = Number(recTotal || 0);
    const current = Number(recCurrent || 0) || (total > 0 ? 1 : 0);
    row.setAttribute('data-recurrence-total', String(total));
    row.setAttribute('data-recurrence-current', String(current));
    const fixedBtn = row.querySelector('.fixed-toggle-btn');
    if (!fixedBtn || !fixedBtn.parentElement) return;
    let badge = row.querySelector('.recurrence-count-badge');
    if (isFixed && total > 0) {
        if (!badge) {
            badge = document.createElement('button');
            badge.type = 'button';
            badge.setAttribute('data-action', 'edit-recurrence');
            badge.setAttribute('data-item-id', row.id);
            badge.className = 'recurrence-count-badge ml-1 px-1.5 py-0.5 rounded text-[11px] font-semibold bg-blue-100 dark:bg-blue-900/40 text-blue-700 dark:text-blue-300 hover:bg-blue-200 dark:hover:bg-blue-900/60 transition-colors whitespace-nowrap';
            fixedBtn.parentElement.appendChild(badge);
        }
        badge.textContent = current + '/' + total;
        badge.setAttribute('title', (window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.i18n.recurrenceEditTitle) || 'Click to change installment count (0 = indefinite)');
    } else if (badge) {
        badge.remove();
    }
}

window.renderRecurrenceBadge = renderRecurrenceBadge;

window.editTransactionRecurrence = function(rowId) {
    const row = document.getElementById(rowId);
    if (!row || row.classList.contains('row-bill-locked') || row.getAttribute('data-readonly') === 'true' || row.getAttribute('data-mode') === 'edit') return;
    const itemId = rowId.replace('item-', '');
    if (itemId === 'NEW' || itemId === 'new-item-template') return;
    const i18n = (window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.i18n) || {};
    const curTotal = Number(row.getAttribute('data-recurrence-total') || 0);
    window.GenericModal.show({
        type: 'info',
        title: i18n.recurrenceModalTitle || 'Recurring Occurrences',
        message:
            '<div class="text-left space-y-2">' +
            '<label class="block text-sm font-medium text-slate-700 dark:text-slate-200">' +
            (i18n.recurrenceModalLabel || 'How many times? (0 = indefinite, e.g. 10 = 10x counting this one)') +
            '</label>' +
            '<input type="number" id="modal-recurrence-total" min="0" max="120" value="' + curTotal + '" ' +
            'class="w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 p-2 text-right">' +
            '</div>',
        buttons: [
            {
                text: i18n.save || 'Save',
                primary: true,
                onClick: function() {
                    const input = document.getElementById('modal-recurrence-total');
                    const total = Math.max(0, Math.min(120, parseInt((input && input.value) || '0', 10) || 0));
                    sendToggleFixedRequest(row, itemId, true, total);
                }
            },
            { text: i18n.cancel || 'Cancel', primary: false }
        ]
    });
};

function sendToggleFixedRequest(row, itemId, newFixed, recurrenceTotal) {
    const rowId = row.id;
    const requestData = {
        'transaction_id': itemId,
        'set_fixed': newFixed,
        'allow_closed_edit': !!(window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.isEditingClosedBill)
    };
    if (typeof recurrenceTotal === 'number') {
        requestData.recurrence_total = recurrenceTotal;
    }

    fetch(window.FLOWGROUP_CONFIG.urls.toggleTransactionFixed, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': window.FLOWGROUP_CSRF, 'X-Requested-With': 'XMLHttpRequest' },
        body: JSON.stringify(requestData)
    })
    .then(response => {
        if (!response.ok) {
            return response.json().then(err => Promise.reject(err));
        }
        return response.json();
    })
    .then(data => {
        if (data.status === 'success') {
            const effectiveFixed = !!data.is_fixed;
            row.setAttribute('data-fixed', effectiveFixed.toString());
            row.classList.toggle('row-fixed', effectiveFixed);

            const fixedBtn = row.querySelector('.fixed-toggle-btn');
            if (fixedBtn) {
                fixedBtn.classList.toggle('bg-blue-600', effectiveFixed);
                fixedBtn.classList.toggle('text-white', effectiveFixed);
                fixedBtn.classList.toggle('hover:bg-blue-700', effectiveFixed);
                fixedBtn.classList.toggle('bg-gray-200', !effectiveFixed);
                fixedBtn.classList.toggle('dark:bg-gray-700', !effectiveFixed);
                fixedBtn.classList.toggle('text-gray-400', !effectiveFixed);
                fixedBtn.classList.toggle('dark:text-gray-500', !effectiveFixed);
                fixedBtn.setAttribute('data-action', 'toggle-fixed');
                fixedBtn.setAttribute('data-item-id', rowId);
            }

            renderRecurrenceBadge(row, effectiveFixed, data.recurrence_current, data.recurrence_total);

            const mobileFixedBtn = row.querySelector('.mobile-fixed-btn');
            if (mobileFixedBtn) {
                mobileFixedBtn.classList.toggle('active', effectiveFixed);
                mobileFixedBtn.setAttribute('data-action', 'toggle-transaction-fixed');
                mobileFixedBtn.setAttribute('data-row-id', rowId);
            }

            row.style.transform = 'translateX(0)';
            row.classList.remove('actions-revealed', 'fixed-revealed');
            row.setAttribute('draggable', 'true');

            showSuccessMessage(effectiveFixed ? window.FLOWGROUP_CONFIG.i18n.transactionMarkedFixed : window.FLOWGROUP_CONFIG.i18n.transactionNotFixed);
        } else {
            alert(data.error || data.message || window.FLOWGROUP_CONFIG.i18n.networkError);
        }
    })
    .catch(error => {
        const errorMessage = error.error || error.message || error.toString();
        alert(window.FLOWGROUP_CONFIG.i18n.networkError + ': ' + errorMessage);
    });
}

window.toggleTransactionFixed = function(rowId) {
    const row = document.getElementById(rowId);
    if (!row) return;
    if (row.classList.contains('row-bill-locked') || row.getAttribute('data-readonly') === 'true' || row.getAttribute('data-mode') === 'edit') return;
    const itemId = rowId.replace('item-', '');
    if (itemId === 'NEW' || itemId === 'new-item-template') {
        alert(window.FLOWGROUP_CONFIG.i18n.pleaseSaveTransactionBeforeFixed);
        return;
    }

    const currentFixed = row.getAttribute('data-fixed') === 'true';
    const newFixed = !currentFixed;
    if (newFixed && window.GenericModal && typeof window.GenericModal.show === 'function') {
        const i18n = (window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.i18n) || {};
        window.GenericModal.show({
            type: 'info',
            title: i18n.recurrenceModalTitle || 'Recurring Occurrences',
            message:
                '<div class="text-left space-y-2">' +
                '<label class="block text-sm font-medium text-slate-700 dark:text-slate-200">' +
                (i18n.recurrenceModalLabel || 'How many times? (0 = indefinite, e.g. 10 = 10x counting this one)') +
                '</label>' +
                '<input type="number" id="modal-recurrence-total" min="0" max="120" value="0" ' +
                'class="w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 p-2 text-right">' +
                '</div>',
            buttons: [
                {
                    text: i18n.save || 'Save',
                    primary: true,
                    onClick: function() {
                        const input = document.getElementById('modal-recurrence-total');
                        const total = Math.max(0, Math.min(120, parseInt((input && input.value) || '0', 10) || 0));
                        sendToggleFixedRequest(row, itemId, true, total);
                    }
                },
                { text: i18n.cancel || 'Cancel', primary: false }
            ]
        });
        return;
    }
    sendToggleFixedRequest(row, itemId, newFixed, 0);
};

window.toggleNewItemFixed = function() {
    // Recurring toggle is locked while adding a new item; configure via modal after saving
    return;
};

window.toggleNewItemRealized = function(rowId) {
    const row = document.getElementById(rowId || 'new-item-template') || document.getElementById('new-item-template');
    if (!row) return;
    const toggleBtn = row.querySelector('.realized-toggle-new');
    if (!toggleBtn) return;
    const toggleCircle = toggleBtn.querySelector('span');
    const isRealized = toggleBtn.classList.contains('bg-green-500');
    if (isRealized) {
        toggleBtn.classList.remove('bg-green-500');
        toggleBtn.classList.add('bg-gray-300', 'dark:bg-gray-600');
        if (toggleCircle) toggleCircle.classList.remove('translate-x-4');
    } else {
        toggleBtn.classList.remove('bg-gray-300', 'dark:bg-gray-600');
        toggleBtn.classList.add('bg-green-500');
        if (toggleCircle) toggleCircle.classList.add('translate-x-4');
    }
};

window.addNewRow = function() {
    console.log('[addNewRow] Called');
    const templateRow = document.getElementById('new-item-template');
    if (!templateRow) {
        console.error('[addNewRow] Template not found');
        return;
    }

    // Ensure controls inside template row are always enabled when opening (except recurring toggle, locked until saved)
    templateRow.querySelectorAll('input, select, button').forEach(el => {
        if (el.classList.contains('fixed-toggle-new')) return;
        el.disabled = false;
        el.style.opacity = '';
        el.style.cursor = '';
        el.style.pointerEvents = '';
    });

    // Debug current state
    const hasHiddenClass = templateRow.classList.contains('hidden');
    const computedDisplay = window.getComputedStyle(templateRow).display;
    console.log('[addNewRow] Has hidden class:', hasHiddenClass, 'Computed display:', computedDisplay);

    // Check if template is already visible by checking both class and display
    const isHidden = hasHiddenClass || computedDisplay === 'none';

    if (isHidden) {
        console.log('[addNewRow] Template is hidden, showing it now');

        // CRITICAL FIX: Hide empty state row if it exists (FlowGroup with no items)
        const emptyStateRow = document.getElementById('empty-state-row');
        if (emptyStateRow) {
            emptyStateRow.style.display = 'none';
            console.log('[addNewRow] Empty state row hidden');
        }

        // Ensure date field is initialized BEFORE showing the row
        setNewItemTemplateDate(templateRow);

        // CRITICAL FIX: Remove both class and inline style
        templateRow.classList.remove('hidden');
        templateRow.style.display = '';  // Remove any inline display: none

        console.log('[addNewRow] Template visible, scrolling into view');

        // Scroll template into view
        templateRow.scrollIntoView({ behavior: 'smooth', block: 'center' });

        const descInput = templateRow.querySelector('input[data-field="description"]');
        if (descInput) {
            setTimeout(() => {
                descInput.focus();
                console.log('[addNewRow] Focused on description input');
            }, 100);
        }
    } else {
        // Template already visible, just focus
        console.log('[addNewRow] Template already visible, just focusing');
        const descInput = templateRow.querySelector('input[data-field="description"]');
        if (descInput) {
            descInput.focus();
        }
    }
};

window.saveItem = function(rowId) {
    console.log('[saveItem] Called with rowId:', rowId);
    const row = document.getElementById(rowId);
    if (!row) {
        console.error('[saveItem] Row not found:', rowId);
        return;
    }

    // CRITICAL FIX: Prevent double save - check if already saving
    if (row.dataset.saving === 'true') {
        console.log('[saveItem] Already saving, ignoring duplicate call');
        return;
    }
    row.dataset.saving = 'true';

    // FIXED: Use Dashboard pattern - always get transaction_id from data-item-id attribute
    const transactionId = row.getAttribute('data-item-id');
    const isNew = (rowId === 'new-item-template' || !transactionId || transactionId === 'NEW');

    const descInput = row.querySelector('input[data-field="description"]');
    const amountInput = row.querySelector('input[data-field="amount"]');
    const dateInput = row.querySelector('input[data-field="date"]');
    const memberSelect = row.querySelector('select[data-field="member_id"]');
    if (!descInput || !amountInput || !dateInput) {
        row.dataset.saving = 'false';
        window.GenericModal.alert(window.FLOWGROUP_CONFIG.i18n.descriptionAmountDateRequired);
        return;
    }
    const description = descInput.value.trim();
    // Send locale-formatted value directly - backend handles parsing
    const amount = amountInput.value;
    const date = dateInput.value;
    const memberId = memberSelect ? memberSelect.value : '';

    // Get realized value - for new items read from toggle, for existing read from attribute
    let realized = false;
    if (isNew) {
        const toggleNew = row.querySelector('.realized-toggle-new');
        realized = toggleNew ? toggleNew.classList.contains('bg-green-500') : false;
    } else {
        realized = row.getAttribute('data-realized') === 'true';
    }

    // Get fixed value - new items are always saved non-fixed; configure recurrence via modal after saving
    const fixed = isNew ? false : (row.getAttribute('data-fixed') === 'true');

    // Validate only description is required (amount can be 0)
    if (!description) {
        row.dataset.saving = 'false';
        window.GenericModal.alert(window.FLOWGROUP_CONFIG.i18n.descriptionRequired || 'Description is required.');
        return;
    }

    // Closed/paid card bill guard: when not in Edit Bill mode, allow only post-closing items
    const cfg = window.FLOWGROUP_CONFIG || {};
    if (cfg.isCardView &&
        cfg.isBillLocked &&
        !cfg.isEditingClosedBill &&
        cfg.cardClosingDate &&
        date <= cfg.cardClosingDate) {
        row.dataset.saving = 'false';
        window.GenericModal.alert(
            (cfg.i18n.closedBillDateError ||
                'This bill is closed. Choose a date after %(date)s for the next bill, or click Edit Bill to modify the closed bill.')
                .replace('%(date)s', cfg.cardClosingDate)
        );
        return;
    }

    console.log('[saveItem] Transaction ID:', transactionId);
    console.log('[saveItem] Is New:', isNew);
    console.log('[saveItem] Description:', description);
    console.log('[saveItem] Amount:', amount);

    const flowGroupId = document.getElementById('flow-group-form').getAttribute('data-flow-group-id');

    // FIXED: Use Dashboard pattern - send 'transaction_id' (backend expects this field name!)
    // For new items, send null, not 'NEW'
    const recurrenceTotal = fixed ? Number(row.getAttribute('data-recurrence-total') || 0) : 0;

    const data = {
        flow_group_id: flowGroupId,
        transaction_id: isNew ? null : transactionId,  // Send null for new items
        description: description,
        amount: amount,
        date: date,
        member_id: memberId,
        is_fixed: fixed,  // Backend expects 'is_fixed'
        recurrence_total: recurrenceTotal,
        realized: realized,
        allow_closed_edit: !!cfg.isEditingClosedBill
    };

    console.log('[saveItem] Sending data:', JSON.stringify(data, null, 2));

    fetch(window.FLOWGROUP_CONFIG.urls.saveFlowItem, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': window.FLOWGROUP_CSRF, 'X-Requested-With': 'XMLHttpRequest' },
        body: JSON.stringify(data)
    })
    .then(response => {
        if (!response.ok) {
            console.error('[saveItem] HTTP error:', response.status, response.statusText);
            return response.json().then(err => Promise.reject(err)).catch(() => Promise.reject({ error: `HTTP ${response.status}` }));
        }
        return response.json();
    })
    .then(data => {
        if (data.status === 'success') {
            const cfg = window.FLOWGROUP_CONFIG || {};
            const resolvedBucket = data.bill_bucket || (
                cfg.isCardView && cfg.cardClosingDate && data.date > cfg.cardClosingDate
                    ? 'next' : 'current'
            );

            if (data.moved_to_next_bill) {
                if (isNew) {
                    resetNewItemTemplateRow(row);
                } else {
                    row.remove();
                }
                updateSummary();
                row.dataset.saving = 'false';
                const movedMsg = data.moved_direction === 'previous'
                    ? (cfg.i18n.movedToBill || 'Item moved to Bill (%(period)s).')
                    : (cfg.i18n.movedToNextBill || 'Item added to Next Bill (%(period)s).');
                showSuccessMessage(
                    movedMsg.replace('%(period)s', data.next_bill_label || '')
                );
                return;
            }

            if (isNew) {
                // Clone the template row instead of converting it
                const templateRow = row;
                const newRow = templateRow.cloneNode(true);

                // Insert the new row before the template
                templateRow.parentNode.insertBefore(newRow, templateRow);

                // Update row ID and attributes
                newRow.id = 'item-' + data.transaction_id;
                newRow.setAttribute('data-item-id', data.transaction_id);
                newRow.dataset.saving = 'false';
                newRow.setAttribute('data-mode', 'display');
                newRow.setAttribute('data-realized', data.realized ? 'true' : 'false');
                newRow.setAttribute('data-fixed', data.is_fixed ? 'true' : 'false');
                newRow.setAttribute('draggable', 'true');
                // Remove mobile-initialized flag so new row gets touch listeners
                newRow.removeAttribute('data-mobile-initialized');

                // Add row status classes for mobile color indication
                newRow.classList.add('draggable-row');
                if (data.realized) {
                    newRow.classList.add('row-realized');
                    newRow.classList.remove('row-not-realized');
                } else {
                    newRow.classList.add('row-not-realized');
                    newRow.classList.remove('row-realized');
                }
                if (data.is_fixed) {
                    newRow.classList.add('row-fixed');
                }

                // Update the drag handle cell
                const dragCell = newRow.querySelector('.drag-handle-cell');
                if (dragCell) {
                    // Build mobile fixed button HTML
                    let mobileFixedBtnHtml = '';
                    if (window.FLOWGROUP_CONFIG.memberRoleForPeriod !== 'CHILD') {
                        const activeClass = data.is_fixed ? 'active' : '';
                        mobileFixedBtnHtml = `<div class="mobile-fixed-btn-container">
                            <button type="button" data-action="toggle-transaction-fixed" data-row-id="item-${data.transaction_id}"
                                class="mobile-fixed-btn ${activeClass}" title="Mark as recurring expense">
                                <svg class="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.5"
                                        d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8m0-5v5h5" />
                                </svg>
                            </button>
                        </div>`;
                    }

                    dragCell.innerHTML = mobileFixedBtnHtml +
                        '<span class="material-symbols-outlined text-gray-400 dark:text-gray-500 drag-handle cursor-grab active:cursor-grabbing">drag_indicator</span>' +
                        '<button type="button" data-action="save" data-row-id="item-' + data.transaction_id + '" class="edit-save-icon" style="display: none;">' +
                        '<span class="material-symbols-outlined text-green-500 text-2xl">check_circle</span></button>';
                }

                // Update action buttons
                const actionsDisplay = newRow.querySelector('.actions-display');
                if (actionsDisplay) {
                    actionsDisplay.innerHTML =
                        '<button type="button" data-action="edit" data-row-id="item-' + data.transaction_id + '" class="p-1 text-slate-500 hover:text-primary">' +
                        '<span class="material-symbols-outlined text-lg">edit</span></button>' +
                        '<button type="button" data-action="delete" data-row-id="item-' + data.transaction_id + '" class="p-1 text-slate-500 hover:text-red-500">' +
                        '<span class="material-symbols-outlined text-lg">delete</span></button>';
                    actionsDisplay.classList.remove('hidden');
                }

                // Update action edit buttons with correct row ID and actions
                const actionsEdit = newRow.querySelector('.actions-edit');
                if (actionsEdit) {
                    actionsEdit.innerHTML =
                        '<button type="button" data-action="save" data-row-id="item-' + data.transaction_id + '" class="p-1 text-primary hover:text-primary/80">' +
                        '<span class="material-symbols-outlined text-lg">check</span></button>' +
                        '<button type="button" data-action="cancel" data-row-id="item-' + data.transaction_id + '" class="p-1 text-slate-500 hover:text-red-500">' +
                        '<span class="material-symbols-outlined text-lg">close</span></button>';
                    actionsEdit.classList.add('hidden');
                }

                // Convert Realized toggle
                const realizedToggleNew = newRow.querySelector('.realized-toggle-new');
                if (realizedToggleNew) {
                    const realizedCell = realizedToggleNew.closest('td');
                    const bgClass = data.realized ? 'bg-green-500' : 'bg-gray-300 dark:bg-gray-600';
                    const translateClass = data.realized ? 'translate-x-4' : '';
                    realizedCell.innerHTML =
                        '<div class="flex items-center justify-center w-full">' +
                        '<button type="button" data-toggle="realized" data-item-id="item-' + data.transaction_id + '" data-current-state="' + (data.realized ? 'true' : 'false') + '" ' +
                        'class="realized-toggle relative inline-block w-10 h-6 transition duration-200 ease-in-out rounded-full cursor-pointer ' + bgClass + '">' +
                        '<span class="absolute left-1 top-1 inline-block w-4 h-4 transition-transform duration-200 ease-in-out transform bg-white rounded-full ' + translateClass + '"></span>' +
                        '</button></div>';
                }

                // Convert Fixed toggle
                const fixedToggleNew = newRow.querySelector('.fixed-toggle-new');
                if (fixedToggleNew && window.FLOWGROUP_CONFIG.memberRoleForPeriod !== 'CHILD') {
                    const fixedCell = fixedToggleNew.closest('td');
                    const bgClass = data.is_fixed ? 'bg-blue-600 text-white hover:bg-blue-700' : 'bg-gray-200 dark:bg-gray-700 text-gray-400 dark:text-gray-500 hover:bg-blue-200 dark:hover:bg-blue-900/30';
                    fixedCell.innerHTML =
                        '<div class="flex items-center justify-center w-full">' +
                        '<button type="button" data-action="toggle-fixed" data-item-id="item-' + data.transaction_id + '" ' +
                        'class="fixed-toggle-btn inline-flex items-center justify-center w-8 h-8 rounded transition-all duration-200 ' + bgClass + '" ' +
                        'title="Mark as recurring expense">' +
                        '<svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">' +
                        '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8m0-5v5h5" />' +
                        '</svg></button></div>';
                    renderRecurrenceBadge(newRow, !!data.is_fixed, data.recurrence_current, data.recurrence_total);
                }

                // Create date display
                const dateDisplayCell = newRow.querySelector('.cell-date-display');
                if (dateDisplayCell) {
                    const shortDate = (typeof formatDateOnlyShort === 'function')
                        ? formatDateOnlyShort(data.date)
                        : String(data.date).slice(0, 10);
                    const [day, month] = shortDate.split('/');
                    dateDisplayCell.innerHTML =
                        '<span class="date-full">' + data.date + '</span>' +
                        '<span class="date-short">' + day + '/' + month + '</span>';
                }

                // Clean up budget edit cell: remove stale template mobile actions
                // (server-rendered edit cells don't have mobile action buttons)
                const budgetEditCell = newRow.querySelector('.cell-budget-edit');
                if (budgetEditCell) {
                    const staleMobileActions = budgetEditCell.querySelector('.mobile-actions-btns');
                    if (staleMobileActions) staleMobileActions.remove();
                    budgetEditCell.classList.remove('amount-cell-with-actions');
                }

                // Add mobile action buttons to amount display cell
                const budgetDisplayCell = newRow.querySelector('.cell-budget-display');
                if (budgetDisplayCell) {
                    budgetDisplayCell.classList.add('amount-cell-with-actions');
                    let mobileActionsDiv = budgetDisplayCell.querySelector('.mobile-actions-btns');
                    if (!mobileActionsDiv) {
                        mobileActionsDiv = document.createElement('div');
                        mobileActionsDiv.className = 'mobile-actions-btns';
                        budgetDisplayCell.appendChild(mobileActionsDiv);
                    }
                    mobileActionsDiv.innerHTML =
                        '<button type="button" data-action="edit" data-row-id="item-' + data.transaction_id + '" class="mobile-action-btn edit-btn">' +
                        '<span class="material-symbols-outlined">edit</span></button>' +
                        '<button type="button" data-action="delete" data-row-id="item-' + data.transaction_id + '" class="mobile-action-btn delete-btn">' +
                        '<span class="material-symbols-outlined">delete</span></button>';
                }

                // Switch to display mode and populate values
                newRow.setAttribute('data-bill-bucket', resolvedBucket);
                newRow.classList.toggle('next-bill-expense-row', resolvedBucket === 'next');
                newRow.classList.toggle('legacy-migration-expense-row', resolvedBucket === 'legacy_migration');
                if (resolvedBucket === 'next') {
                    newRow.setAttribute('title', window.FLOWGROUP_CONFIG.i18n.nextBill || 'Next bill');
                } else {
                    newRow.removeAttribute('title');
                }
                toggleEditMode('item-' + data.transaction_id, false);
                updateRowDisplay('item-' + data.transaction_id, { 
                    id: data.transaction_id, 
                    description: data.description, 
                    amount: data.amount, 
                    date: data.date, 
                    member_id: data.member_id, 
                    member_name: data.member_name, // Added member_name to fix blank field
                    realized: data.realized, 
                    fixed: data.is_fixed 
                });

                resetNewItemTemplateRow(templateRow);

                // CRITICAL FIX: Hide empty state row permanently after first item is saved
                const emptyStateRow = document.getElementById('empty-state-row');
                if (emptyStateRow) {
                    emptyStateRow.style.display = 'none';
                    console.log('[saveItem] Empty state row hidden permanently (first item saved)');
                }

                // Update summary (budget warning handled by backend broadcast)
                updateSummary();

                // Re-initialize features
                initializeDragAndDrop();
                initMobileExpenseFeatures();

                // Reset saving flag
                row.dataset.saving = 'false';
            } else {
                // Existing item - just update display
                row.setAttribute('data-bill-bucket', resolvedBucket);
                row.classList.toggle('next-bill-expense-row', resolvedBucket === 'next');
                row.classList.toggle('legacy-migration-expense-row', resolvedBucket === 'legacy_migration');
                if (resolvedBucket === 'next') {
                    row.setAttribute('title', window.FLOWGROUP_CONFIG.i18n.nextBill || 'Next bill');
                } else {
                    row.removeAttribute('title');
                }
                const itemData = { id: data.transaction_id, description: data.description, amount: data.amount, date: data.date, member_id: data.member_id, realized: data.realized, fixed: data.is_fixed };
                updateRowDisplay(rowId, itemData);
                renderRecurrenceBadge(row, !!data.is_fixed, data.recurrence_current, data.recurrence_total);
                updateSummary();
                // Budget warning handled by backend broadcast

                // Reset saving flag
                row.dataset.saving = 'false';
            }
        } else if (data.status === 'error' && data.error === 'duplicate_name') {
            alert(window.FLOWGROUP_CONFIG.i18n.duplicateName);
            row.dataset.saving = 'false';
        } else {
            alert(data.error || window.FLOWGROUP_CONFIG.i18n.networkError);
            row.dataset.saving = 'false';
        }
    })
    .catch(error => {
        console.error('[saveItem] Error:', error);
        const errorMessage = error.error || error.message || error.toString();
        alert(window.FLOWGROUP_CONFIG.i18n.networkError + ': ' + errorMessage);
        row.dataset.saving = 'false';
    });
};

function resetNewItemTemplateRow(templateRow) {
    if (!templateRow) return;
    const descInput = templateRow.querySelector('input[data-field="description"]');
    if (descInput) descInput.value = '';

    const amountInput = templateRow.querySelector('input[data-field="amount"]');
    if (amountInput) amountInput.value = '0' + window.FLOWGROUP_CONFIG.decimalSeparator + '00';

    const dateInput = templateRow.querySelector('input[data-field="date"]');
    if (dateInput) {
        const today = getTodayInUserTimezone();
        dateInput.value = today;
        const displayDate = (typeof formatDateOnlyShort === 'function')
            ? formatDateOnlyShort(today)
            : String(today).slice(0, 10);
        dateInput.setAttribute('data-display-value', displayDate);
    }

    const realizedToggle = templateRow.querySelector('.realized-toggle-new');
    if (realizedToggle) {
        const toggleCircle = realizedToggle.querySelector('span');
        realizedToggle.classList.remove('bg-green-500');
        realizedToggle.classList.add('bg-gray-300', 'dark:bg-gray-600');
        if (toggleCircle) toggleCircle.classList.remove('translate-x-4');
    }

    const fixedToggle = templateRow.querySelector('.fixed-toggle-new');
    if (fixedToggle) {
        fixedToggle.setAttribute('data-fixed', 'false');
        fixedToggle.disabled = true;
    }

    templateRow.classList.add('hidden');
    templateRow.style.display = 'none';
}

function updateRowDisplay(rowId, data) {
    const row = document.getElementById(rowId);
    if (!row) return;
    row.setAttribute('data-realized', data.realized ? 'true' : 'false');
    row.setAttribute('data-fixed', data.fixed ? 'true' : 'false');
    const descInput = row.querySelector('input[data-field="description"]');
    const amountInput = row.querySelector('input[data-field="amount"]');
    const dateInput = row.querySelector('input[data-field="date"]');
    const memberSelect = row.querySelector('select[data-field="member"], select[data-field="member_id"]');
    
    // Update input values (edit mode)
    if (descInput) descInput.value = data.description;
    if (amountInput) amountInput.value = formatAmountForInput(data.amount, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator);
    if (dateInput) dateInput.value = data.date;
    if (memberSelect) memberSelect.value = data.member_id || '';

    // Update display spans (display mode) - CRITICAL FIX for blank fields
    const descDisplay = row.querySelector('.cell-description-display');
    if (descDisplay) {
        descDisplay.textContent = data.description || '';
    }

    const amountDisplay = row.querySelector('.cell-budget-display');
    if (amountDisplay) {
        // Ensure data.amount is a valid number
        const amountValue = parseFloat(data.amount || 0);

        // Check if value is negative BEFORE using Math.abs()
        const isNegative = amountValue < 0;

        // Format amount using FLOWGROUP_CONFIG settings (always use local config, not RealtimeUI)
        const parts = Math.abs(amountValue).toFixed(2).split('.');
        const integerPart = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, window.FLOWGROUP_CONFIG.thousandSeparator);

        // Format as "CA$ -5,00" for negative, "CA$ 5,00" for positive
        const formattedAmount = window.FLOWGROUP_CONFIG.currencySymbol + ' ' + (isNegative ? '-' : '') + integerPart + window.FLOWGROUP_CONFIG.decimalSeparator + parts[1];

        // Preserve mobile action buttons if they exist
        const mobileActions = amountDisplay.querySelector('.mobile-actions-btns');
        if (mobileActions) {
            // Remove text nodes only
            Array.from(amountDisplay.childNodes).forEach(node => {
                if (node.nodeType === Node.TEXT_NODE) node.remove();
            });
            // Insert formatted amount at start
            amountDisplay.insertBefore(document.createTextNode(formattedAmount + '\n'), amountDisplay.firstChild);
        } else {
            amountDisplay.textContent = formattedAmount;
        }
    }

    const memberDisplay = row.querySelector('.cell-member-display');
    if (memberDisplay) {
        if (data.member_name) {
            memberDisplay.textContent = data.member_name;
        } else if (data.member) {
            memberDisplay.textContent = data.member;
        } else if (memberSelect) {
            const selectedOption = memberSelect.options[memberSelect.selectedIndex];
            memberDisplay.textContent = selectedOption ? selectedOption.text : '-';
        }
        
        // Always sync the data attribute if possible
        const mid = data.member_id || (data.member && typeof data.member === 'object' ? data.member.id : '');
        if (mid) {
            memberDisplay.setAttribute('data-member-id', mid);
        }
    }

    // Update date display (date-full and date-short spans)
    const dateDisplayCell = row.querySelector('.cell-date-display');
    if (dateDisplayCell && data.date) {
        const shortDate = (typeof formatDateOnlyShort === 'function')
            ? formatDateOnlyShort(data.date)
            : String(data.date).slice(0, 10);
        const [day, month] = shortDate.split('/');
        dateDisplayCell.innerHTML =
            '<span class="date-full">' + data.date + '</span>' +
            '<span class="date-short">' + day + '/' + month + '</span>';
    }

    // Ensure mobile action buttons exist in amount cell
    const budgetDisplayCell = row.querySelector('.cell-budget-display');
    if (budgetDisplayCell) {
        budgetDisplayCell.classList.add('amount-cell-with-actions');
        let mobileActionsDiv = budgetDisplayCell.querySelector('.mobile-actions-btns');
        if (!mobileActionsDiv) {
            // Create mobile actions if they don't exist
            mobileActionsDiv = document.createElement('div');
            mobileActionsDiv.className = 'mobile-actions-btns';
            mobileActionsDiv.innerHTML =
                '<button type="button" data-action="edit" data-row-id="' + rowId + '" class="mobile-action-btn edit-btn">' +
                '<span class="material-symbols-outlined">edit</span></button>' +
                '<button type="button" data-action="delete" data-row-id="' + rowId + '" class="mobile-action-btn delete-btn">' +
                '<span class="material-symbols-outlined">delete</span></button>';
            budgetDisplayCell.appendChild(mobileActionsDiv);
        }
    }

    const toggle = row.querySelector('.realized-toggle');
    const toggleCircle = toggle ? toggle.querySelector('span') : null;
    if (toggle) {
        if (data.realized) {
            toggle.classList.remove('bg-gray-300', 'dark:bg-gray-600');
            toggle.classList.add('bg-green-500');
            if (toggleCircle) toggleCircle.classList.add('translate-x-4');
            row.classList.remove('row-not-realized');
            row.classList.add('row-realized');
        } else {
            toggle.classList.remove('bg-green-500');
            toggle.classList.add('bg-gray-300', 'dark:bg-gray-600');
            if (toggleCircle) toggleCircle.classList.remove('translate-x-4');
            row.classList.remove('row-realized');
            row.classList.add('row-not-realized');
        }
        toggle.setAttribute('data-toggle', 'realized');
        toggle.setAttribute('data-item-id', rowId);
        toggle.setAttribute('data-current-state', data.realized ? 'true' : 'false');
    }
    const fixedBtn = row.querySelector('.fixed-toggle-btn');
    const mobileFixedBtn = row.querySelector('.mobile-fixed-btn');
    const isFixed = !!data.fixed;
    if (fixedBtn) {
        fixedBtn.classList.toggle('bg-blue-600', isFixed);
        fixedBtn.classList.toggle('text-white', isFixed);
        fixedBtn.classList.toggle('hover:bg-blue-700', isFixed);
        fixedBtn.classList.toggle('bg-gray-200', !isFixed);
        fixedBtn.classList.toggle('dark:bg-gray-700', !isFixed);
        fixedBtn.classList.toggle('text-gray-400', !isFixed);
        fixedBtn.classList.toggle('dark:text-gray-500', !isFixed);
        fixedBtn.classList.toggle('hover:bg-blue-200', !isFixed);
        fixedBtn.classList.toggle('dark:hover:bg-blue-900/30', !isFixed);
    }
    if (mobileFixedBtn) {
        mobileFixedBtn.classList.toggle('active', isFixed);
    }
    toggleEditMode(rowId, false);
}

window.toggleEditMode = function(rowId, startEdit) {
    const row = document.getElementById(rowId);
    if (!row) {
        console.error('[toggleEditMode] Row not found:', rowId);
        return;
    }

    const itemId = rowId.replace('item-', '');
    if (itemId === 'NEW' || itemId === 'new-item-template') return;

    // Find the action divs
    const actionsDisplay = row.querySelector('.actions-display');
    const actionsEdit = row.querySelector('.actions-edit');

    // Find all display/edit cell pairs
    const displayCells = row.querySelectorAll('[class*="-display"]');
    const editCells = row.querySelectorAll('[class*="-edit"]');

    if (startEdit) {
        // Enter edit mode
        row.classList.add('editing');
        row.setAttribute('data-mode', 'edit');

        // CRITICAL FIX: Disable drag when in edit mode (allows save button to work!)
        row.setAttribute('draggable', 'false');
        row.classList.remove('draggable-row');

        // MOBILE FIX: Reset row position when entering edit mode
        row.style.transform = 'translateX(0)';
        row.classList.remove('actions-revealed', 'fixed-revealed');

        // MOBILE FIX: Show save button, hide drag handle
        const dragHandle = row.querySelector('.drag-handle');
        const saveIcon = row.querySelector('.edit-save-icon');
        if (dragHandle) dragHandle.style.display = 'none';
        if (saveIcon) saveIcon.style.display = 'inline-block';

        // Hide display cells, show edit cells
        displayCells.forEach(cell => {
            if (cell.classList.contains('actions-display')) return; // Skip action buttons
            cell.classList.add('hidden');
        });
        editCells.forEach(cell => {
            if (cell.classList.contains('actions-edit')) return; // Skip action buttons
            cell.classList.remove('hidden');
        });

        // Show edit actions, hide display actions
        if (actionsDisplay) actionsDisplay.classList.add('hidden');
        if (actionsEdit) actionsEdit.classList.remove('hidden');

        // CRITICAL: Restore input values from display values when entering edit mode
        // This ensures we always edit the saved value, not a cached/stale value
        const descDisplay = row.querySelector('.cell-description-display');
        const descInput = row.querySelector('input[data-field="description"]');
        if (descDisplay && descInput) {
            descInput.value = descDisplay.textContent.trim();
        }

        const amountDisplay = row.querySelector('.cell-budget-display');
        const amountInput = row.querySelector('input[data-field="amount"]');
        if (amountDisplay && amountInput) {
            // Get just the amount text without mobile action buttons
            const amountText = amountDisplay.childNodes[0]?.textContent?.trim() || amountDisplay.textContent.trim();
            // Remove currency symbol
            const numericPart = amountText.replace(/^[^\d-]+/, '').trim();
            amountInput.value = numericPart;
        }

        const dateDisplay = row.querySelector('.cell-date-display .date-full');
        const dateInput = row.querySelector('input[data-field="date"]');
        if (dateDisplay && dateInput) {
            dateInput.value = dateDisplay.textContent.trim();
        }

        const memberDisplay = row.querySelector('.cell-member-display');
        const memberSelect = row.querySelector('select[data-field="member_id"]');
        if (memberDisplay && memberSelect) {
            const memberId = memberDisplay.getAttribute('data-member-id');
            if (memberId) {
                memberSelect.value = memberId;
            }
        }

        // Lock recurring controls while editing the item
        row.querySelectorAll('.fixed-toggle-btn, .recurrence-count-badge, .mobile-fixed-btn').forEach(el => {
            el.disabled = true;
        });

        console.log('[toggleEditMode] Entered edit mode for:', rowId);
    } else {
        // Exit edit mode
        row.classList.remove('editing');
        row.setAttribute('data-mode', 'display');

        // Re-enable recurring controls when exiting edit mode (unless bill is locked)
        if (!row.classList.contains('row-bill-locked')) {
            row.querySelectorAll('.fixed-toggle-btn, .recurrence-count-badge, .mobile-fixed-btn').forEach(el => {
                el.disabled = false;
            });
        }

        // CRITICAL FIX: Re-enable drag when exiting edit mode
        row.setAttribute('draggable', 'true');
        row.classList.add('draggable-row');

        // MOBILE FIX: Reset row position when exiting edit mode
        row.style.transform = 'translateX(0)';
        row.classList.remove('actions-revealed', 'fixed-revealed');

        // MOBILE FIX: Show drag handle, hide save button
        const dragHandle = row.querySelector('.drag-handle');
        const saveIcon = row.querySelector('.edit-save-icon');
        if (dragHandle) dragHandle.style.display = 'inline';
        if (saveIcon) saveIcon.style.display = 'none';

        // Show display cells, hide edit cells
        displayCells.forEach(cell => {
            if (cell.classList.contains('actions-display')) return; // Skip action buttons
            cell.classList.remove('hidden');
        });
        editCells.forEach(cell => {
            if (cell.classList.contains('actions-edit')) return; // Skip action buttons
            cell.classList.add('hidden');
        });

        // Show display actions, hide edit actions
        if (actionsDisplay) actionsDisplay.classList.remove('hidden');
        if (actionsEdit) actionsEdit.classList.add('hidden');

        console.log('[toggleEditMode] Exited edit mode for:', rowId);
    }
};

/**
 * Cancel edit mode and restore original values
 */
window.cancelEdit = function(rowId) {
    console.log('[cancelEdit] Called with rowId:', rowId);
    const row = document.getElementById(rowId);
    if (!row) {
        console.error('[cancelEdit] Row not found:', rowId);
        return;
    }

    // Reset saving flag if it was set
    row.dataset.saving = 'false';

    // Restore input values from display values
    const descDisplay = row.querySelector('.cell-description-display');
    const descInput = row.querySelector('input[data-field="description"]');
    if (descDisplay && descInput) {
        descInput.value = descDisplay.textContent.trim();
    }

    const amountDisplay = row.querySelector('.cell-budget-display');
    const amountInput = row.querySelector('input[data-field="amount"]');
    if (amountDisplay && amountInput) {
        // Get just the amount text without mobile action buttons
        const amountText = amountDisplay.childNodes[0]?.textContent?.trim() || amountDisplay.textContent.trim();
        amountInput.value = amountText;
    }

    const dateDisplay = row.querySelector('.cell-date-display .date-full');
    const dateInput = row.querySelector('input[data-field="date"]');
    if (dateDisplay && dateInput) {
        dateInput.value = dateDisplay.textContent.trim();
    }

    const memberDisplay = row.querySelector('.cell-member-display');
    const memberSelect = row.querySelector('select[data-field="member_id"]');
    if (memberDisplay && memberSelect) {
        const memberId = memberDisplay.getAttribute('data-member-id');
        if (memberId) {
            memberSelect.value = memberId;
        }
    }

    // Exit edit mode
    toggleEditMode(rowId, false);
    console.log('[cancelEdit] Restored original values and exited edit mode for:', rowId);
};

window.cancelNewRow = function(rowId) {
    console.log('[cancelNewRow] Called with rowId:', rowId);
    const template = document.getElementById('new-item-template');
    if (!template) {
        console.error('[cancelNewRow] Template not found');
        return;
    }

    console.log('[cancelNewRow] Before hide - classList:', template.classList.toString(), 'display:', template.style.display, 'computedDisplay:', window.getComputedStyle(template).display);

    // Hide the template
    template.classList.add('hidden');
    // CRITICAL FIX: Also set inline style to ensure it's fully hidden
    template.style.display = 'none';
    // CRITICAL FIX: Reset transform from swipe gesture
    template.style.transform = 'translateX(0)';
    // CRITICAL FIX: Reset mobile swipe state
    template.classList.remove('actions-revealed', 'fixed-revealed');

    console.log('[cancelNewRow] After hide - classList:', template.classList.toString(), 'display:', template.style.display, 'computedDisplay:', window.getComputedStyle(template).display);

    // CRITICAL FIX: Show empty state row if there are no items (FlowGroup is empty)
    const tbody = document.getElementById('expense-items-body');
    if (tbody) {
        const itemRows = tbody.querySelectorAll('tr[id^="item-"]:not(#new-item-template)');
        if (itemRows.length === 0) {
            // No items exist, show empty state
            const emptyStateRow = document.getElementById('empty-state-row');
            if (emptyStateRow) {
                emptyStateRow.style.display = '';
                console.log('[cancelNewRow] Empty state row shown (no items)');
            }
        }
    }

    // Reset all inputs
    const inputs = template.querySelectorAll('input, select');
    inputs.forEach(input => {
        if (input.type === 'text' || input.type === 'date') {
            if (input.getAttribute('data-field') === 'amount') {
                input.value = '0' + window.FLOWGROUP_CONFIG.decimalSeparator + '00';
            } else if (input.getAttribute('data-field') !== 'date') {
                input.value = '';
            }
        } else if (input.tagName === 'SELECT') {
            input.selectedIndex = 0;
        }
    });

    // Reset realized toggle
    const realizedToggle = template.querySelector('.realized-toggle-new');
    if (realizedToggle) {
        const toggleCircle = realizedToggle.querySelector('span');
        realizedToggle.classList.remove('bg-green-500');
        realizedToggle.classList.add('bg-gray-300', 'dark:bg-gray-600');
        if (toggleCircle) toggleCircle.classList.remove('translate-x-4');
    }

    // Reset fixed toggle (always stays disabled while adding)
    const fixedToggle = template.querySelector('.fixed-toggle-new');
    if (fixedToggle) {
        fixedToggle.setAttribute('data-fixed', 'false');
        fixedToggle.disabled = true;
    }

    console.log('[cancelNewRow] Template hidden and reset');
};

window.deleteItem = async function(rowId) {
    const row = document.getElementById(rowId);
    if (!row) return;
    if (row.classList.contains('row-bill-locked') || row.getAttribute('data-readonly') === 'true') return;
    const itemId = rowId.replace('item-', '');
    if (itemId === 'NEW') return;

    // Use GenericModal.confirm (returns Promise)
    const confirmed = await window.GenericModal.confirm(
        window.FLOWGROUP_CONFIG.i18n.confirmDeleteItem,
        window.FLOWGROUP_CONFIG.i18n.confirmDeleteTitle || 'Confirm Deletion'
    );

    if (!confirmed) {
        return; // User cancelled
    }

    // User confirmed - proceed with deletion
    fetch(window.FLOWGROUP_CONFIG.urls.deleteFlowItem, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': window.FLOWGROUP_CSRF, 'X-Requested-With': 'XMLHttpRequest' },
        body: JSON.stringify({
            transaction_id: itemId,
            allow_closed_edit: !!(window.FLOWGROUP_CONFIG && window.FLOWGROUP_CONFIG.isEditingClosedBill)
        })
    })
    .then(response => response.json())
    .then(data => {
        if (data.status === 'success') {
            row.remove();
            updateSummary();
            // Budget warning handled by backend broadcast
        } else {
            window.GenericModal.alert(data.error || window.FLOWGROUP_CONFIG.i18n.networkError);
        }
    })
    .catch(error => {
        console.error('Error:', error);
        window.GenericModal.alert(window.FLOWGROUP_CONFIG.i18n.networkError);
    });
};

function initializeDragAndDrop() {
    const tbody = document.getElementById('expense-items-body');
    if (!tbody) return;
    if (tbody.dataset.dragInitialized === 'true') return;
    tbody.dataset.dragInitialized = 'true';
    let draggedElement = null;
    let touchStartY = 0;
    let touchCurrentY = 0;
    let placeholder = null;
    tbody.addEventListener('touchstart', handleTouchDragStart, { passive: false });
    tbody.addEventListener('touchmove', handleTouchDragMove, { passive: false });
    tbody.addEventListener('touchend', handleTouchDragEnd, { passive: false });
    tbody.addEventListener('dragstart', handleDragStart);
    tbody.addEventListener('dragover', handleDragOver);
    tbody.addEventListener('dragenter', handleDragEnter);
    tbody.addEventListener('dragleave', handleDragLeave);
    tbody.addEventListener('drop', handleDrop);
    tbody.addEventListener('dragend', handleDragEnd);
    function handleTouchDragStart(e) {
        // MOBILE FIX: Only activate drag if touch started on drag handle
        const dragHandle = e.target.closest('.drag-handle, .drag-handle-cell');
        if (!dragHandle) return; // Not touching drag handle, allow swipe gestures

        const target = e.target.closest('tr[draggable="true"]');
        if (!target) return;
        const itemId = target.id.replace('item-', '');
        if (itemId === 'NEW' || itemId === 'new-item-template') return;
        draggedElement = target;
        touchStartY = e.touches[0].clientY;
        placeholder = document.createElement('tr');
        placeholder.className = 'placeholder-row';
        placeholder.innerHTML = '<td colspan="100%" class="h-16 bg-blue-100 dark:bg-blue-900/30 border-2 border-dashed border-blue-400"></td>';
        draggedElement.style.opacity = '0.5';
        e.preventDefault();
    }
    function handleTouchDragMove(e) {
        if (!draggedElement) return;
        touchCurrentY = e.touches[0].clientY;
        const deltaY = touchCurrentY - touchStartY;
        draggedElement.style.transform = `translateY(${deltaY}px)`;
        const rows = Array.from(tbody.querySelectorAll('tr[id^="item-"]')).filter(row => {
            const id = row.id.replace('item-', '');
            return id !== 'NEW' && id !== 'new-item-template' && row !== draggedElement;
        });
        let insertBefore = null;
        rows.forEach(row => {
            const box = row.getBoundingClientRect();
            const offset = touchCurrentY - box.top - box.height / 2;
            if (offset < 0 && !insertBefore) { insertBefore = row; }
        });
        if (placeholder.parentNode) { placeholder.remove(); }
        const totalsRow = document.getElementById('totals-row');
        if (insertBefore) {
            tbody.insertBefore(placeholder, insertBefore);
        } else if (totalsRow) {
            tbody.insertBefore(placeholder, totalsRow);
        } else {
            tbody.appendChild(placeholder);
        }
        e.preventDefault();
    }
    function handleTouchDragEnd(e) {
        if (!draggedElement) return;
        draggedElement.style.opacity = '';
        draggedElement.style.transform = '';
        if (placeholder.parentNode) {
            tbody.insertBefore(draggedElement, placeholder);
            placeholder.remove();
            reorderItems();
        }
        draggedElement = null;
        touchStartY = 0;
        touchCurrentY = 0;
        e.preventDefault();
    }
    function handleDragStart(e) {
        const target = e.target.closest('tr[draggable="true"]');
        if (!target) return;
        const itemId = target.id.replace('item-', '');
        if (itemId === 'NEW' || itemId === 'new-item-template') {
            e.preventDefault();
            return;
        }
        draggedElement = target;
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('text/html', target.innerHTML);
        setTimeout(() => { target.style.opacity = '0.5'; }, 0);
    }
    function handleDragOver(e) {
        if (e.preventDefault) { e.preventDefault(); }
        e.dataTransfer.dropEffect = 'move';
        return false;
    }
    function handleDragEnter(e) {
        const target = e.target.closest('tr[id^="item-"]');
        if (!target || target === draggedElement) return;
        const itemId = target.id.replace('item-', '');
        if (itemId === 'NEW' || itemId === 'new-item-template') return;
        target.classList.add('drag-over');
    }
    function handleDragLeave(e) {
        const target = e.target.closest('tr[id^="item-"]');
        if (!target) return;
        target.classList.remove('drag-over');
    }
    function handleDrop(e) {
        if (e.stopPropagation) { e.stopPropagation(); }
        const target = e.target.closest('tr[id^="item-"]');
        if (!target || target === draggedElement) return;
        if (target.dataset.readonly === 'true') return;
        const itemId = target.id.replace('item-', '');
        if (itemId === 'NEW' || itemId === 'new-item-template') return;
        if (draggedElement !== target) {
            const allRows = Array.from(tbody.querySelectorAll('tr[id^="item-"]'));
            const draggedIndex = allRows.indexOf(draggedElement);
            const targetIndex = allRows.indexOf(target);
            if (draggedIndex < targetIndex) {
                tbody.insertBefore(draggedElement, target.nextSibling);
            } else {
                tbody.insertBefore(draggedElement, target);
            }
            reorderItems();
        }
        return false;
    }
    function handleDragEnd(e) {
        const target = e.target.closest('tr');
        if (target) { target.style.opacity = ''; }
        const allRows = tbody.querySelectorAll('tr[id^="item-"]');
        allRows.forEach(row => { row.classList.remove('drag-over'); });
        draggedElement = null;
    }
}

function reorderItems() {
    const tbody = document.getElementById('expense-items-body');
    if (!tbody) return;
    const rows = Array.from(tbody.querySelectorAll('tr[id^="item-"]')).filter(row => {
        const id = row.id.replace('item-', '');
        return id !== 'NEW' && id !== 'new-item-template' && row.dataset.readonly !== 'true';
    });
    const order = rows.map((row, index) => ({
        id: row.id.replace('item-', ''),
        order: index
    }));
    fetch(window.FLOWGROUP_CONFIG.urls.reorderFlowItems, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': window.FLOWGROUP_CSRF, 'X-Requested-With': 'XMLHttpRequest' },
        // v1.8.1 (T18): the endpoint contract is {items: [{id, order}]}.
        // The old payload ({order: [{id, position}]}) was silently rejected
        // with 400 "No items data provided", so reorder never persisted.
        body: JSON.stringify({ items: order })
    })
    .then(response => response.json())
    .then(data => {
        if (data.status !== 'success') {
            console.error('Error reordering items:', data.error);
        }
    })
    .catch(error => {
        console.error('Error:', error);
        alert(window.FLOWGROUP_CONFIG.i18n.networkErrorSavingOrder);
    });
}

function initializeNewItemToggle() {
    // REMOVED: Template already has 'hidden' class in HTML
    // Adding display: none inline causes addNewRow() to fail
    // const template = document.getElementById('new-item-template');
    // if (template) {
    //     template.classList.add('hidden');
    //     template.style.display = 'none';
    // }
}

function updateSummary(customBudget, customRealized) {
    const budgetInput = document.querySelector('input[name="budgeted_amount"]');
    const budgetValue = customBudget !== undefined ? parseFloat(customBudget) : (budgetInput ? parseFloat(parseLocaleNumber(budgetInput.value, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator)) : 0);
    let totalEstimated = 0;
    let totalRealized = customRealized !== undefined ? parseFloat(customRealized) : 0;
    let totalNextBill = 0;
    const legacyTotals = {};
    const rows = document.querySelectorAll('tr[id^="item-"]');
    rows.forEach(row => {
        const itemId = row.id.replace('item-', '');
        if (itemId !== 'NEW' && itemId !== 'new-item-template') {
            const amountInput = row.querySelector('input[data-field="amount"]');
            if (amountInput && amountInput.value) {
                const amount = parseFloat(parseLocaleNumber(amountInput.value, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator)) || 0;
                const bucket = row.getAttribute('data-bill-bucket');
                if (bucket === 'legacy_migration') {
                    const legacyMonth = row.getAttribute('data-legacy-month') || '';
                    if (legacyMonth) {
                        legacyTotals[legacyMonth] = (legacyTotals[legacyMonth] || 0) + amount;
                    }
                } else if (bucket === 'next') {
                    totalNextBill += amount;
                } else {
                    totalEstimated += amount;
                    if (customRealized === undefined && row.getAttribute('data-realized') === 'true') {
                        totalRealized += amount;
                    }
                }
            }
        }
    });
    const estimatedDisplays = [document.getElementById('total-expenses-desktop'), document.getElementById('total-expenses-mobile')];
    const realizedDisplays = [document.getElementById('total-realized-desktop'), document.getElementById('total-realized-mobile')];
    const nextBillDisplays = [document.getElementById('card-bill-next-desktop'), document.getElementById('card-bill-next-mobile-value')];

    const formattedEstimated = formatCurrency(totalEstimated, window.FLOWGROUP_CONFIG.currencySymbol, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator);
    const formattedRealized = formatCurrency(totalRealized, window.FLOWGROUP_CONFIG.currencySymbol, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator);
    const formattedNextBill = formatCurrency(totalNextBill, window.FLOWGROUP_CONFIG.currencySymbol, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator);

    estimatedDisplays.forEach(el => { if (el) el.textContent = formattedEstimated; });
    realizedDisplays.forEach(el => { if (el) el.textContent = formattedRealized; });
    nextBillDisplays.forEach(el => {
        if (el) {
            el.textContent = formattedNextBill;
            el.setAttribute('data-card-bill-next', totalNextBill.toFixed(2));
        }
    });
    document.querySelectorAll('[data-legacy-subtotal]').forEach(el => {
        const legacyMonth = el.getAttribute('data-legacy-subtotal') || '';
        const legacyAmt = legacyTotals[legacyMonth] || 0;
        el.textContent = formatCurrency(legacyAmt, window.FLOWGROUP_CONFIG.currencySymbol, window.FLOWGROUP_CONFIG.thousandSeparator, window.FLOWGROUP_CONFIG.decimalSeparator);
    });

    // Totals row is now updated via backend calculation and WebSocket broadcasts
    // No need to calculate totals in JavaScript anymore
}

// Initialize mobile swipe and tap functionality for expense items
function initMobileExpenseFeatures() {
    'use strict';

    const isMobile = window.matchMedia('(max-width: 768px)').matches;

    if (!isMobile) {
        console.log('[MOBILE EXPENSE] Not mobile viewport, skipping mobile features');
        return; // Only run on mobile devices
    }

    console.log('[MOBILE EXPENSE] Initializing mobile features for expense items');
    const swipeableRows = document.querySelectorAll('.swipeable-row');
    console.log('[MOBILE EXPENSE] Found', swipeableRows.length, 'swipeable rows');

    swipeableRows.forEach(row => {
        // Skip if already initialized
        if (row.dataset.mobileInitialized === 'true') {
            return;
        }
        row.dataset.mobileInitialized = 'true';

        let startX = 0;
        let currentX = 0;
        let isDragging = false;
        let startTime = 0;
        const swipeThreshold = 60; // Minimum pixels to trigger swipe
        const tapTimeThreshold = 200; // Max ms for tap detection
        const tapMinTime = 50; // Min ms to register as intentional tap (avoid scroll touches)
        const scrollThreshold = 15; // Vertical pixels to consider as scroll

        let startY = 0;
        let currentY = 0;
        let isScrolling = false; // true = vertical scroll detected, ignore all swipe/tap

        // Touch start
        row.addEventListener('touchstart', (e) => {
            if (row.classList.contains('row-bill-locked') || row.getAttribute('data-readonly') === 'true') return;
            // Se começou no drag handle, NÃO processar swipe
            const isDragHandle = e.target.closest('.drag-handle');
            if (isDragHandle) {
                return;
            }

            // Ignore if touching action buttons or check icon
            if (e.target.closest('.mobile-action-btn')) return;
            if (e.target.closest('.mobile-fixed-btn')) return;
            if (e.target.closest('.edit-save-icon')) return;

            startX = e.touches[0].clientX;
            currentX = startX;
            startY = e.touches[0].clientY;
            currentY = startY;
            startTime = Date.now();
            isDragging = false;
            isScrolling = false;
        }, { passive: true });

        // Touch move
        row.addEventListener('touchmove', (e) => {
            if (row.classList.contains('row-bill-locked') || row.getAttribute('data-readonly') === 'true') return;
            // Se já detectou scroll, ignora tudo
            if (isScrolling) return;

            if (e.target.closest('.mobile-action-btn')) return;
            if (e.target.closest('.mobile-fixed-btn')) return;
            if (e.target.closest('.edit-save-icon')) return;

            currentX = e.touches[0].clientX;
            currentY = e.touches[0].clientY;
            const deltaX = currentX - startX;
            const deltaY = currentY - startY;

            // Detect vertical scroll - if vertical movement is greater, it's a scroll
            if (!isDragging && Math.abs(deltaY) > scrollThreshold && Math.abs(deltaY) > Math.abs(deltaX)) {
                isScrolling = true;
                return;
            }

            // In edit mode: allow swipe right to cancel
            if (row.dataset.mode === 'edit') {
                if (deltaX > 0 && Math.abs(deltaX) > Math.abs(deltaY)) {
                    isDragging = true;
                    const translateX = Math.min(deltaX, 120);
                    row.style.transform = `translateX(${translateX}px)`;
                    row.style.transition = 'none';
                }
            } else {
                // In display mode: swipe left to reveal edit/delete, swipe right to reveal fixed button
                // Only start swipe if horizontal movement is dominant
                if (Math.abs(deltaX) > 10 && Math.abs(deltaX) > Math.abs(deltaY)) {
                    isDragging = true;
                    if (deltaX < 0) {
                        // Swipe left - reveal edit/delete buttons
                        const translateX = Math.max(deltaX, -120);
                        row.style.transform = `translateX(${translateX}px)`;
                        row.style.transition = 'none';
                    } else {
                        // Swipe right - reveal fixed button
                        const translateX = Math.min(deltaX, 80);
                        row.style.transform = `translateX(${translateX}px)`;
                        row.style.transition = 'none';
                    }
                }
            }
        }, { passive: true });

        // Touch end
        row.addEventListener('touchend', (e) => {
            if (row.classList.contains('row-bill-locked') || row.getAttribute('data-readonly') === 'true') return;
            // Se foi scroll, não processar nada
            if (isScrolling) {
                isScrolling = false;
                return;
            }

            const deltaX = currentX - startX;
            const deltaY = currentY - startY;
            const deltaTime = Date.now() - startTime;
            row.style.transition = 'transform 0.3s ease-out';

            // In edit mode: swipe right to cancel
            if (row.dataset.mode === 'edit') {
                if (deltaX > swipeThreshold && Math.abs(deltaX) > Math.abs(deltaY)) {
                    console.log('[MOBILE EXPENSE SWIPE] Canceling edit mode for:', row.id);
                    // CRITICAL FIX: If it's the template, call cancelNewRow, otherwise cancelEdit
                    if (row.id === 'new-item-template') {
                        window.cancelNewRow('new-item-template');
                    } else {
                        window.cancelEdit(row.id);
                    }
                } else {
                    row.style.transform = 'translateX(0)';
                    // Still in edit mode, keep drag disabled
                }
            } else {
                // Check if row has revealed actions - if so, reset position instead of toggling realized
                const hasRevealedActions = row.classList.contains('actions-revealed') || row.classList.contains('fixed-revealed');

                // Tap detection for realized toggle - only if no revealed actions
                // Added: minimum time check and vertical movement check to avoid scroll touches
                if (!isDragging && Math.abs(deltaX) < 10 && Math.abs(deltaY) < scrollThreshold &&
                    deltaTime >= tapMinTime && deltaTime < tapTimeThreshold) {
                    if (hasRevealedActions) {
                        // Row has revealed actions - reset position instead of toggling
                        console.log('[MOBILE EXPENSE TAP] Resetting position (actions revealed)');
                        row.style.transform = 'translateX(0)';
                        row.classList.remove('actions-revealed', 'fixed-revealed');
                        // CRITICAL FIX: Re-enable drag when returning to original position
                        row.setAttribute('draggable', 'true');
                    } else {
                        // No revealed actions - toggle realized
                        const rowId = row.id;
                        console.log('[MOBILE EXPENSE TAP] Toggling realized:', rowId);
                        toggleRealized(rowId);
                    }
                }
                // Swipe left to reveal edit/delete actions
                else if (deltaX < -swipeThreshold && Math.abs(deltaX) > Math.abs(deltaY)) {
                    row.style.transform = 'translateX(-120px)';
                    row.classList.add('actions-revealed');
                    row.classList.remove('fixed-revealed');
                    // CRITICAL FIX: Disable drag when swipe is revealed (allows buttons to work!)
                    row.setAttribute('draggable', 'false');
                }
                // Swipe right to reveal fixed button
                else if (deltaX > swipeThreshold && Math.abs(deltaX) > Math.abs(deltaY)) {
                    row.style.transform = 'translateX(80px)';
                    row.classList.add('fixed-revealed');
                    row.classList.remove('actions-revealed');
                    // CRITICAL FIX: Disable drag when swipe is revealed (allows fixed button to work!)
                    row.setAttribute('draggable', 'false');
                } else {
                    row.style.transform = 'translateX(0)';
                    row.classList.remove('actions-revealed', 'fixed-revealed');
                    // CRITICAL FIX: Re-enable drag when returning to original position
                    row.setAttribute('draggable', 'true');
                }
            }

            isDragging = false;
            isScrolling = false;
        }, { passive: true });

        // Close actions when tapping outside
        _onDoc('touchstart', (e) => {
            if (!row.contains(e.target) && (row.classList.contains('actions-revealed') || row.classList.contains('fixed-revealed'))) {
                row.style.transform = 'translateX(0)';
                row.classList.remove('actions-revealed', 'fixed-revealed');
                // CRITICAL FIX: Re-enable drag when returning to original position
                row.setAttribute('draggable', 'true');
            }
        }, { passive: true });
    });

    // Add change event listener to all expense date inputs to update display value
    const dateInputs = document.querySelectorAll('.date-input-field');
    dateInputs.forEach(input => {
        // Set initial display value
        const dateValue = input.value; // YYYY-MM-DD format
        if (dateValue) {
            const [year, month, day] = dateValue.split('-');
            const displayValue = `${day}/${month}`;
            input.setAttribute('data-display-value', displayValue);
        }

        // Update display value when date changes
        input.addEventListener('change', function() {
            const dateValue = this.value; // YYYY-MM-DD format
            if (dateValue) {
                const [year, month, day] = dateValue.split('-');
                const displayValue = `${day}/${month}`;
                this.setAttribute('data-display-value', displayValue);
                console.log('[MOBILE EXPENSE DATE] Updated display value:', displayValue);
            }
        });
    });
}

// Mobile keyboard handling - scroll input into view when keyboard opens
function initMobileKeyboardHandling() {
    if (window.innerWidth > 768) return;

    _onDoc('focus', function(e) {
        const input = e.target;
        if (!input.matches('input, select, textarea')) return;

        setTimeout(() => {
            if (window.visualViewport) {
                const keyboardHeight = window.innerHeight - window.visualViewport.height;
                if (keyboardHeight > 50) {
                    input.scrollIntoView({
                        behavior: 'smooth',
                        block: 'center',
                        inline: 'nearest'
                    });
                }
            } else {
                input.scrollIntoView({
                    behavior: 'smooth',
                    block: 'center',
                    inline: 'nearest'
                });
            }
        }, 300);
    }, true);
}

// Capture global exports once so SMPage can restore them when re-mounting FlowGroup
const _flowGroupExports = {
    handleAmazonChange: window.handleAmazonChange,
    toggleKidsGroupRealized: window.toggleKidsGroupRealized,
    toggleFlowGroupRecurring: window.toggleFlowGroupRecurring,
    toggleCreditCardClosed: window.toggleCreditCardClosed,
    setBillLockedState: window.setBillLockedState,
    syncEditClosedBillUI: window.syncEditClosedBillUI,
    toggleEditClosedBill: window.toggleEditClosedBill,
    blockAllFields: blockAllFields,
    deleteFlowGroup: window.deleteFlowGroup,
    toggleRealized: window.toggleRealized,
    renderRecurrenceBadge: renderRecurrenceBadge,
    editTransactionRecurrence: window.editTransactionRecurrence,
    toggleTransactionFixed: window.toggleTransactionFixed,
    toggleNewItemFixed: window.toggleNewItemFixed,
    toggleNewItemRealized: window.toggleNewItemRealized,
    addNewRow: window.addNewRow,
    saveItem: window.saveItem,
    toggleEditMode: window.toggleEditMode,
    cancelEdit: window.cancelEdit,
    cancelNewRow: window.cancelNewRow,
    deleteItem: window.deleteItem,
    updateSummary: updateSummary,
};

function mountFlowGroupPage() {
    if (!document.getElementById('flowgroup-config')) return;
    if (window.SMPage) {
        window.SMPage.bindGlobals(_flowGroupExports);
    }
    _initFlowGroupFormGuard();
    initMobileExpenseFeatures();
    initMobileKeyboardHandling();
    if (typeof window.initCreditCardsPage === 'function') {
        window.initCreditCardsPage();
    }
}

if (window.SMPage) {
    window.SMPage.register('flowgroup', mountFlowGroupPage);
}

function _bootFlowGroup() {
    if (window.SMPage && !window.SMPage.isRegistered('flowgroup')) {
        window.SMPage.register('flowgroup', mountFlowGroupPage);
    }
    if (document.getElementById('flowgroup-config')) {
        if (window.SMPage) {
            window.SMPage.mount('flowgroup');
        } else {
            mountFlowGroupPage();
        }
    }
}

// Mobile top bar overflow menu (CSP-safe, delegated)
function _closeMobileMoreMenu() {
    const menu = document.getElementById('fg-mobile-more-menu');
    const btn = document.getElementById('fg-mobile-more-btn');
    if (menu) menu.classList.add('hidden');
    if (btn) btn.setAttribute('aria-expanded', 'false');
}

document.addEventListener('click', function (event) {
    const moreBtn = event.target.closest('#fg-mobile-more-btn');
    if (moreBtn) {
        event.preventDefault();
        const menu = document.getElementById('fg-mobile-more-menu');
        if (!menu) return;
        const willOpen = menu.classList.contains('hidden');
        menu.classList.toggle('hidden', !willOpen);
        moreBtn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
        return;
    }
    const menu = document.getElementById('fg-mobile-more-menu');
    if (menu && !menu.classList.contains('hidden')) {
        if (!event.target.closest('#fg-mobile-more-menu') || event.target.closest('[data-action]')) {
            _closeMobileMoreMenu();
        }
    }
});

document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
        _closeMobileMoreMenu();
    }
});

if (document.readyState !== 'complete') {
    document.addEventListener('DOMContentLoaded', _bootFlowGroup);
}

})();
