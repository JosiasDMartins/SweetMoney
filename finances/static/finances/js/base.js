/**
 * Base Template JavaScript
 * External JavaScript file (CSP compliant - no inline scripts)
 * Handles: Dark mode toggle, DPI scaling, Period management, Admin warning, Modals, PWA, WebSocket init, UI Components
 * Version: 20261224-003 - Added formatDateOnly, formatDateOnlyShort, and formatTimestampInUserTimezone helpers
 */

// ===== 0. TIMEZONE HELPERS =====
function getUserTimezone() {
    return document.getElementById('base-config')?.dataset?.userTimezone || 'UTC';
}

/**
 * Returns today's date (YYYY-MM-DD) in the user's configured timezone.
 *
 * 'en-CA' locale reliably formats as YYYY-MM-DD regardless of the browser
 * language. This avoids the classic off-by-one bug where new Date().toISOString()
 * (which is UTC) would report the next day for users behind UTC (e.g. 9 PM in
 * Saskatoon / UTC-6 is already the next day in UTC).
 */
function getTodayInUserTimezone() {
    try {
        return new Intl.DateTimeFormat('en-CA', {
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            timeZone: getUserTimezone()
        }).format(new Date());
    } catch (e) {
        console.error('[getTodayInUserTimezone] Falling back to UTC date:', e);
        return new Date().toISOString().split('T')[0];
    }
}

/**
 * Formats a calendar date-only string (YYYY-MM-DD) without timezone shifts.
 * Parses as UTC midnight and formats in UTC so the day never drifts off-by-one.
 */
function formatDateOnly(dateStr, options) {
    if (!dateStr) return '';
    const iso = String(dateStr).slice(0, 10);
    const parsed = new Date(iso + 'T00:00:00Z');
    if (isNaN(parsed.getTime())) return iso;
    const fmtOpts = Object.assign(
        { year: 'numeric', month: 'short', day: 'numeric' },
        options || {},
        { timeZone: 'UTC' }
    );
    try {
        return new Intl.DateTimeFormat(undefined, fmtOpts).format(parsed);
    } catch (e) {
        return iso;
    }
}

/**
 * Formats a calendar date-only string (YYYY-MM-DD) as DD/MM without timezone shifts.
 */
function formatDateOnlyShort(dateStr) {
    if (!dateStr) return '';
    const iso = String(dateStr).slice(0, 10);
    const parts = iso.split('-');
    if (parts.length === 3) {
        return parts[2] + '/' + parts[1];
    }
    return formatDateOnly(iso, { day: '2-digit', month: '2-digit' });
}

/**
 * Formats a real UTC ISO timestamp in the user's configured timezone.
 */
function formatTimestampInUserTimezone(isoStr, options) {
    if (!isoStr) return '';
    const parsed = new Date(isoStr);
    if (isNaN(parsed.getTime())) return String(isoStr).slice(0, 16).replace('T', ' ');
    const fmtOpts = Object.assign(
        { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' },
        options || {},
        { timeZone: getUserTimezone() }
    );
    try {
        return new Intl.DateTimeFormat(undefined, fmtOpts).format(parsed);
    } catch (e) {
        return String(isoStr).slice(0, 16).replace('T', ' ');
    }
}

window.formatDateOnly = formatDateOnly;
window.formatDateOnlyShort = formatDateOnlyShort;
window.formatTimestampInUserTimezone = formatTimestampInUserTimezone;

// ===== 1. DARK MODE & DPI SCALING INITIALIZATION =====
// NOTE: Initial dark mode and DPI scaling are handled by dark_mode_init.js (loaded in <head>)
// This prevents FOUC (Flash of Unstyled Content) and post-paint zoom snaps on page load.
// The toggle functionality below only handles user interactions after page load.

// ===== WAIT FOR DOM BEFORE CONTINUING =====
document.addEventListener('DOMContentLoaded', function () {
    'use strict';

    // ===== 3. LOAD CONFIGURATION FROM DATA ATTRIBUTES =====
    initializeBaseConfig();

    // ===== 4. ADMIN WARNING MODAL =====
    initializeAdminWarning();

    // ===== 5. CREATE PERIOD MODAL =====
    initializeCreatePeriodModal();

    // ===== 6. DELETE PERIOD MODAL =====
    initializeDeletePeriodModal();

    // ===== 7. DARK MODE TOGGLE =====
    initializeDarkModeToggle();

    // ===== 8. PWA SERVICE WORKER & VERSION MANAGEMENT =====
    initializePWA();

    // ===== 9. WEBSOCKET INITIALIZATION (if authenticated) =====
    initializeWebSocket();

    // ===== 10. UI COMPONENTS (Sidebar, Period Dropdown) =====
    initializeUIComponents();

    // ===== 11. IMAGE ERROR HANDLING (CSP Compliant) =====
    initializeImageErrorHandling();
});

// ===== 3. CONFIGURATION INITIALIZATION =====
function initializeBaseConfig() {
    const config = document.getElementById('base-config');
    if (!config) {
        console.warn('[Base] Configuration element not found - some features may not work');
        return;
    }

    // Translation strings for base.html JavaScript
    window.BASE_I18N = {
        errorLoadingPeriodDetails: config.dataset.i18nErrorLoadingPeriodDetails,
        errorLoadingPeriod: config.dataset.i18nErrorLoadingPeriod,
        pwaIosInstructions: config.dataset.i18nPwaIosInstructions,
        pwaIosStep1: config.dataset.i18nPwaIosStep1,
        pwaIosStep2: config.dataset.i18nPwaIosStep2,
        pwaIosStep3: config.dataset.i18nPwaIosStep3
    };

    // Modal translations
    window.MODAL_I18N = {
        notification: config.dataset.i18nModalNotification,
        warning: config.dataset.i18nModalWarning,
        error: config.dataset.i18nModalError,
        success: config.dataset.i18nModalSuccess,
        confirm: config.dataset.i18nModalConfirm,
        ok: config.dataset.i18nModalOk,
        cancel: config.dataset.i18nModalCancel,
        continue: config.dataset.i18nModalContinue,
        yes: config.dataset.i18nModalYes,
        no: config.dataset.i18nModalNo,
        close: config.dataset.i18nModalClose
    };

    // Period management translations
    window.PERIOD_I18N = {
        creating: config.dataset.i18nPeriodCreating,
        errorCreating: config.dataset.i18nPeriodErrorCreating,
        confirmDelete: config.dataset.i18nPeriodConfirmDelete,
        deleting: config.dataset.i18nPeriodDeleting,
        errorDeleting: config.dataset.i18nPeriodErrorDeleting
    };

    // PWA config
    window.SERVER_VERSION = config.dataset.serverVersion;
    window.DB_VERSION = config.dataset.dbVersion;

    // User config (for WebSocket)
    window.USER_ID = config.dataset.userId;
    window.IS_AUTHENTICATED = config.dataset.isAuthenticated === 'true';

    // Locale settings (for realtime_ui.js)
    window.decimalSeparator = config.dataset.decimalSeparator;
    window.thousandSeparator = config.dataset.thousandSeparator;
    window.currencySymbol = config.dataset.currencySymbol;

    console.log('[Base] Configuration loaded');
}

// ===== 4. ADMIN WARNING MODAL =====
function initializeAdminWarning() {
    const modal = document.getElementById('admin-warning-modal');
    const btn = document.getElementById('btn-dismiss-admin-warning');

    if (btn && modal) {
        console.log('[Admin Warning] Button and modal found, adding event listener');
        btn.addEventListener('click', function () {
            console.log('[Admin Warning] "I Agree" button clicked');
            fetch('/mark-admin-warning-seen/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCookie('csrftoken')
                }
            })
                .then(response => response.json())
                .then(data => {
                    console.log('[Admin Warning] Server response:', data);
                    if (data.status === 'ok') {
                        console.log('[Admin Warning] Modal dismissed successfully');
                        modal.remove();
                    } else {
                        console.warn('[Admin Warning] Unexpected response, removing modal anyway');
                        modal.remove();
                    }
                })
                .catch(error => {
                    console.error('[Admin Warning] Error marking admin warning as seen:', error);
                    modal.remove(); // Remove anyway to not block UI
                });
        });
    } else if (modal && !btn) {
        // Modal exists but button is missing - this is an error in the template
        console.warn('[Admin Warning] Modal exists but dismiss button not found!');
    }
    // If neither exist, that's normal - user has already seen the warning or is not admin
}

// ===== 5. CREATE PERIOD MODAL FUNCTIONS =====
function initializeCreatePeriodModal() {
    const form = document.getElementById('createPeriodForm');
    if (!form) return;

    const startDateInput = document.getElementById('period_start_date');
    const endDateInput = document.getElementById('period_end_date');

    if (startDateInput && endDateInput) {
        startDateInput.addEventListener('change', validatePeriodOverlap);
        endDateInput.addEventListener('change', validatePeriodOverlap);
    }

    form.addEventListener('submit', handleCreatePeriodSubmit);
}

// Exposed globally for event_delegation.js
window.openCreatePeriodModal = function () {
    document.getElementById('createPeriodModal').classList.remove('hidden');
    // Reset form
    document.getElementById('createPeriodForm').reset();
    document.getElementById('overlapWarning').classList.add('hidden');
    document.getElementById('createPeriodBtn').disabled = false;
};

window.closeCreatePeriodModal = function () {
    document.getElementById('createPeriodModal').classList.add('hidden');
};

function validatePeriodOverlap() {
    const startDate = document.getElementById('period_start_date').value;
    const endDate = document.getElementById('period_end_date').value;
    const warningDiv = document.getElementById('overlapWarning');
    const createBtn = document.getElementById('createPeriodBtn');

    if (!startDate || !endDate) {
        warningDiv.classList.add('hidden');
        createBtn.disabled = false;
        return;
    }

    fetch('/api/period/validate-overlap/', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getCookie('csrftoken')
        },
        body: JSON.stringify({
            start_date: startDate,
            end_date: endDate
        })
    })
        .then(response => response.json())
        .then(data => {
            if (data.has_overlap) {
                warningDiv.classList.remove('hidden');
                document.getElementById('overlapMessage').textContent = data.message;
                createBtn.disabled = true;
                createBtn.classList.add('bg-gray-400', 'cursor-not-allowed');
                createBtn.classList.remove('bg-green-600', 'hover:bg-green-700');
            } else {
                warningDiv.classList.add('hidden');
                createBtn.disabled = false;
                createBtn.classList.remove('bg-gray-400', 'cursor-not-allowed');
                createBtn.classList.add('bg-green-600', 'hover:bg-green-700');
            }
        })
        .catch(error => {
            console.error('Error validating period:', error);
        });
}

function handleCreatePeriodSubmit(e) {
    e.preventDefault();

    const startDate = document.getElementById('period_start_date').value;
    const endDate = document.getElementById('period_end_date').value;
    const createBtn = document.getElementById('createPeriodBtn');

    // Disable button during submission
    createBtn.disabled = true;
    createBtn.textContent = window.PERIOD_I18N.creating;

    fetch('/api/period/create/', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getCookie('csrftoken')
        },
        body: JSON.stringify({
            start_date: startDate,
            end_date: endDate
        })
    })
        .then(response => response.json())
        .then(data => {
            console.log('[CreatePeriod] Response:', data);
            
            // Backend returns status: 'success' or status: 'error'
            if (data.status === 'success') {
                // Close the creation modal
                window.closeCreatePeriodModal();
                
                // Show success message using GenericModal
                if (window.GenericModal) {
                    window.GenericModal.show({
                        title: window.MODAL_I18N.success || 'Success',
                        message: data.message || 'Period created successfully',
                        allowHtml: false,
                        type: 'success',
                        buttons: [{
                            text: window.MODAL_I18N.ok || 'OK',
                            primary: true,
                            onClick: function() {
                                // Reload page to refresh period selector
                                window.location.reload();
                            }
                        }]
                    });
                } else {
                    alert(data.message || 'Period created successfully');
                    window.location.reload();
                }
            } else {
                // Error case
                const errorMsg = data.error || data.message || 'Unknown error';
                console.error('[CreatePeriod] Error response:', data);
                alert(window.PERIOD_I18N.errorCreating + ': ' + errorMsg);
                createBtn.disabled = false;
                createBtn.textContent = window.MODAL_I18N.continue;
            }
        })
        .catch(error => {
            console.error('Error creating period:', error);
            alert(window.PERIOD_I18N.errorCreating + ': ' + (error.message || 'Network error'));
            createBtn.disabled = false;
            createBtn.textContent = window.MODAL_I18N.continue;
        });
}

// ===== 6. DELETE PERIOD MODAL FUNCTIONS =====
function initializeDeletePeriodModal() {
    // Modal functions are called by event_delegation.js
    // Nothing to initialize here
}

// Exposed globally for event_delegation.js
window.openDeletePeriodModal = function () {
    const modal = document.getElementById('deletePeriodModal');
    const loadingDiv = document.getElementById('deletePeriodLoading');
    const detailsDiv = document.getElementById('deletePeriodDetails');
    
    // Show loading state
    if (loadingDiv) loadingDiv.classList.remove('hidden');
    if (detailsDiv) detailsDiv.classList.add('hidden');
    
    modal.classList.remove('hidden');
    
    // Get current period from URL
    const urlParams = new URLSearchParams(window.location.search);
    const periodStart = urlParams.get('period');
    
    if (!periodStart) {
        // No period selected, show error
        if (loadingDiv) loadingDiv.classList.add('hidden');
        if (detailsDiv) {
            detailsDiv.classList.remove('hidden');
            document.getElementById('deletePeriodLabel').textContent = 'No period selected';
        }
        return;
    }
    
    // Fetch period details
    fetch(`/api/period/details/?period_start=${encodeURIComponent(periodStart)}`, {
        method: 'GET',
        headers: {
            'Content-Type': 'application/json'
        }
    })
    .then(response => response.json())
    .then(data => {
        if (data.status === 'success') {
            // Hide loading, show details
            if (loadingDiv) loadingDiv.classList.add('hidden');
            if (detailsDiv) detailsDiv.classList.remove('hidden');
            
            // Populate period info
            const periodLabel = document.getElementById('deletePeriodLabel');
            if (periodLabel) {
                periodLabel.textContent = data.period.label;
            }
            
            // Populate summary counts
            document.getElementById('deleteFlowGroupCount').textContent = data.summary.flow_group_count;
            document.getElementById('deleteTransactionCount').textContent = data.summary.transaction_count;
            
            // Populate metrics with currency symbol
            const currencySymbol = data.summary.currency_symbol;
            document.getElementById('deleteCurrencySymbol1').textContent = currencySymbol;
            document.getElementById('deleteCurrencySymbol2').textContent = currencySymbol;
            document.getElementById('deleteCurrencySymbol3').textContent = currencySymbol;
            document.getElementById('deleteCurrencySymbol4').textContent = currencySymbol;
            
            // Format and populate amounts
            document.getElementById('deleteIncomeEstimated').textContent = parseFloat(data.summary.total_income_estimated).toFixed(2);
            document.getElementById('deleteIncomeRealized').textContent = parseFloat(data.summary.total_income_realized).toFixed(2);
            document.getElementById('deleteExpenseEstimated').textContent = parseFloat(data.summary.total_expense_estimated).toFixed(2);
            document.getElementById('deleteExpenseRealized').textContent = parseFloat(data.summary.total_expense_realized).toFixed(2);
        } else {
            console.error('[DeletePeriod] Error fetching details:', data.error);
            // Show error in modal
            if (loadingDiv) loadingDiv.classList.add('hidden');
            if (detailsDiv) {
                detailsDiv.classList.remove('hidden');
                document.getElementById('deletePeriodLabel').textContent = 'Error loading period';
            }
        }
    })
    .catch(error => {
        console.error('[DeletePeriod] Fetch error:', error);
        // Show error in modal
        if (loadingDiv) loadingDiv.classList.add('hidden');
        if (detailsDiv) {
            detailsDiv.classList.remove('hidden');
            document.getElementById('deletePeriodLabel').textContent = 'Error loading period';
        }
    });
};

window.closeDeletePeriodModal = function () {
    const modal = document.getElementById('deletePeriodModal');
    modal.classList.add('hidden');
    delete modal.dataset.periodId;
};

window.confirmDeletePeriod = function () {
    const confirmBtn = document.getElementById('confirmDeleteBtn');
    const deleteButtonText = document.getElementById('deleteButtonText');
    
    if (!confirmBtn) {
        console.error('[DeletePeriod] Confirm button not found');
        return;
    }

    // Get current period start date from URL parameter
    const urlParams = new URLSearchParams(window.location.search);
    const periodStart = urlParams.get('period');
    
    if (!periodStart) {
        console.error('[DeletePeriod] No period parameter in URL - cannot determine which period to delete');
        alert(window.PERIOD_I18N.errorDeleting + ': ' + 'No period selected. Please select a period from the dropdown first.');
        confirmBtn.disabled = false;
        return;
    }

    console.log('[DeletePeriod] Deleting period:', periodStart);

    // Disable button and show loading state
    const originalText = deleteButtonText ? deleteButtonText.textContent : 'Delete Period';
    confirmBtn.disabled = true;
    confirmBtn.style.cursor = 'wait';
    if (deleteButtonText) {
        deleteButtonText.textContent = window.PERIOD_I18N.deleting || 'Deleting...';
    }

    fetch('/api/period/delete/', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getCookie('csrftoken')
        },
        body: JSON.stringify({
            period_start: periodStart
        })
    })
        .then(response => response.json())
        .then(data => {
            if (data.status === 'success') {
                // Redirect to home/dashboard
                window.location.href = data.redirect || '/';
            } else {
                alert(window.PERIOD_I18N.errorDeleting + ': ' + (data.error || 'Unknown error'));
                confirmBtn.disabled = false;
                if (deleteButtonText) {
                    deleteButtonText.textContent = originalText;
                }
                confirmBtn.style.cursor = 'pointer';
            }
        })
        .catch(error => {
            console.error('Error deleting period:', error);
            alert(window.PERIOD_I18N.errorDeleting + ': ' + (error.message || 'Network error'));
            confirmBtn.disabled = false;
            if (deleteButtonText) {
                deleteButtonText.textContent = originalText;
            }
            confirmBtn.style.cursor = 'pointer';
        });
};

// ===== 7. DARK MODE TOGGLE =====
function initializeDarkModeToggle() {
    const themeToggle = document.getElementById('theme-toggle');
    const htmlElement = document.documentElement;
    const iconDark = document.getElementById('icon-dark');
    const iconLight = document.getElementById('icon-light');

    function setIcons() {
        if (!iconDark || !iconLight) return;
        if (htmlElement.classList.contains('dark')) {
            iconDark.style.display = 'none';
            iconLight.style.display = 'inline-block';
        } else {
            iconDark.style.display = 'inline-block';
            iconLight.style.display = 'none';
        }
    }

    // Apply immediately
    setIcons();

    if (themeToggle) {
        themeToggle.addEventListener('click', () => {
            htmlElement.classList.toggle('dark');
            const newTheme = htmlElement.classList.contains('dark') ? 'dark' : 'light';
            htmlElement.style.colorScheme = newTheme;
            localStorage.setItem('theme', newTheme);
            setIcons();
        });
    }
}

// ===== 8. GENERIC MODAL MANAGER =====
// MOVED TO: generic_modal.js (loaded separately for better organization)
// GenericModal provides alert() and confirm() methods via Promise-based API

// ===== 9. PWA SERVICE WORKER REGISTRATION =====
function initializePWA() {
    const SERVER_VERSION = window.SERVER_VERSION || window.DB_VERSION;

    if ('serviceWorker' in navigator) {
        window.addEventListener('load', () => {
            // Register service worker
            const swUrl = document.querySelector('meta[name="service-worker-url"]')?.content || '/service-worker.js';
            navigator.serviceWorker.register(swUrl)
                .then((registration) => {
                    console.log('[PWA] Service Worker registered successfully:', registration.scope);
                    console.log('[PWA] Server version: ' + SERVER_VERSION);

                    // Check for service worker updates every 30 minutes (skip background tabs).
                    // Browsers also automatically check for SW updates on navigation.
                    setInterval(() => {
                        if (!document.hidden) {
                            registration.update();
                        }
                    }, 1800000);
                })
                .catch((error) => {
                    console.error('[PWA] Service Worker registration failed:', error);
                });

            // Listen for service worker updates
            navigator.serviceWorker.addEventListener('controllerchange', () => {
                console.log('[PWA] New service worker activated - reloading page');
                window.location.reload();
            });
        });
    }
}

// ===== 10. WEBSOCKET INITIALIZATION =====
function initializeWebSocket() {
    if (!window.IS_AUTHENTICATED) {
        console.log('[WebSocket] User not authenticated, skipping initialization');
        return;
    }

    // CRITICAL: Do NOT initialize WebSocket on configuration pages
    const currentPath = window.location.pathname;
    const isConfigPage = currentPath.includes('/configurations') || currentPath.includes('/settings');

    if (isConfigPage) {
        console.log('[WebSocket] Skipping initialization on configuration page to avoid DB locks');
        return;
    }

    // Store current user ID for comparison in RealtimeUI
    // Ensure window.USER_ID is globally available and synced to body dataset
    if (typeof window.USER_ID === 'undefined') {
        const config = document.getElementById('base-config');
        window.USER_ID = config?.dataset?.userId || '';
    }
    document.body.dataset.userId = window.USER_ID || '';

    // Create or get WebSocket manager instance
    if (typeof WebSocketManager === 'undefined') {
        console.warn('[WebSocket] WebSocketManager not loaded');
        return;
    }

    // Ensure we only have ONE instance globally
    if (!window.wsManager) {
        console.log('[WebSocket] Creating new WebSocketManager instance');
        window.wsManager = new WebSocketManager();
    } else {
        console.log('[WebSocket] Using existing WebSocketManager instance');
    }

    // Connect if not already connected
    window.wsManager.connect();

    // Show connection status indicator (optional)
    window.wsManager.onConnectionStatus(function (status) {
        const indicator = document.getElementById('ws-status-indicator');
        if (indicator) {
            indicator.className = 'ws-' + status;
            indicator.title = 'WebSocket: ' + status;
        }
    });

    // Register message handlers for real-time updates
    // Note: wsManager.registerHandler only adds if not already present or replaces

    // Multi-currency (v1.8.0): ignore broadcasts belonging to another currency
    // silo so a foreign-currency save never mutates the active dashboard.
    function broadcastMatchesActiveCurrency(data) {
        const cfg = document.getElementById('base-config');
        if (!cfg) return true;
        const active = cfg.dataset.activeCurrency || '';
        if (!active) return true;
        const d = (data && data.data) || {};
        let silo = d.group_currency;
        if (silo === undefined || silo === null || silo === '') {
            silo = (d.flow_group && d.flow_group.currency) ? d.flow_group.currency : d.currency;
        }
        if (!silo) silo = cfg.dataset.defaultCurrency || '';
        return silo === active;
    }

    // v1.8.1 (T19): re-fetch the period list and re-render the base
    // period dropdown in place (used after a remote period_created).
    // Markup mirrors the server-rendered items in base.html.
    function refreshPeriodDropdown() {
        const cfg = document.getElementById('base-config');
        const menu = document.getElementById('period-dropdown-menu');
        const url = cfg?.dataset?.urlGetPeriods;
        if (!menu || !url) return;

        fetch(url, {
            method: 'GET',
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'Accept': 'application/json'
            }
        })
        .then(function (response) { return response.json(); })
        .then(function (payload) {
            const periods = (payload && payload.periods) || [];
            const list = document.createElement('div');
            list.className = 'py-1';

            if (periods.length === 0) {
                const empty = document.createElement('div');
                empty.className = 'px-4 py-2 text-sm text-gray-500';
                empty.textContent = cfg?.dataset?.i18nNoPeriods || 'No periods available';
                list.appendChild(empty);
            }

            periods.forEach(function (period) {
                const link = document.createElement('a');
                link.href = '?period=' + encodeURIComponent(period.value || '');
                link.className = 'block px-4 py-2 text-sm hover:bg-gray-100 dark:hover:bg-gray-700 ' +
                    (period.is_current
                        ? 'bg-primary/10 text-primary font-semibold'
                        : 'text-gray-700 dark:text-gray-300');

                const row = document.createElement('div');
                row.className = 'flex items-center justify-between';

                const label = document.createElement('span');
                label.textContent = period.label || period.value || '';
                row.appendChild(label);

                if (period.is_current) {
                    const dot = document.createElement('span');
                    dot.className = 'text-primary';
                    dot.textContent = '●';
                    row.appendChild(dot);
                } else if (period.has_data) {
                    const dot = document.createElement('span');
                    dot.className = 'text-xs text-gray-400';
                    dot.textContent = '•';
                    row.appendChild(dot);
                }

                link.appendChild(row);
                list.appendChild(link);
            });

            // Replace the dropdown contents in place
            menu.innerHTML = '';
            menu.appendChild(list);
            console.log('[WebSocket] Period dropdown refreshed:', periods.length, 'periods');
        })
        .catch(function (error) {
            console.warn('[WebSocket] Could not refresh period dropdown:', error);
        });
    }

    window.wsManager.registerHandler('transaction_created', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleTransactionCreated(data);
        }
    });

    window.wsManager.registerHandler('transaction_updated', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleTransactionUpdated(data);
        }
    });

    window.wsManager.registerHandler('transaction_deleted', function (data) {
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleTransactionDeleted(data);
        }
    });

    window.wsManager.registerHandler('flowgroup_updated', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleFlowGroupUpdated(data);
        }
    });

    window.wsManager.registerHandler('balance_updated', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleBalanceUpdated(data);
        }
    });

    window.wsManager.registerHandler('bank_balance_updated', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleBankBalanceUpdated(data);
        }
    });

    window.wsManager.registerHandler('bank_balance_deleted', function (data) {
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleBankBalanceDeleted(data);
        }
    });

    window.wsManager.registerHandler('reconciliation_mode_changed', function (data) {
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleReconciliationModeChanged(data);
        }
    });

    window.wsManager.registerHandler('flowgroup_created', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleFlowGroupCreated(data);
        }
    });

    window.wsManager.registerHandler('flowgroup_deleted', function (data) {
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleFlowGroupDeleted(data);
        }
    });

    // v1.8.1 (T17): FlowGroup reorder broadcast was emitted by the server
    // but never handled client-side (handleFlowGroupReordered existed as
    // dead code). Route it through RealtimeUI so the dashboard re-sorts
    // its group rows without a reload. No own-action skip here on purpose:
    // applying it again is idempotent and re-syncs data-order attributes
    // the local drag-and-drop never updates.
    window.wsManager.registerHandler('flowgroup_reordered', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleFlowGroupReordered(data);
        }
    });

    // v1.8.1 (T18): items reordered inside a FlowGroup page.
    window.wsManager.registerHandler('flowgroup_items_reordered', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleFlowItemsReordered(data);
        }
    });

    // v1.8.1 (T18): income items reordered on the dashboard.
    window.wsManager.registerHandler('income_items_reordered', function (data) {
        if (!broadcastMatchesActiveCurrency(data)) return;
        if (typeof window.RealtimeUI !== 'undefined') {
            window.RealtimeUI.handleIncomeItemsReordered(data);
        }
    });

    // Notification handlers are already registered in websocket_manager.js
    // Do not duplicate here to avoid triggering multiple events
    // The websocket_manager.js registers handlers that dispatch 'realtime:notification' events
    // which are then handled by notifications.js

    // Handle period deletion broadcasts
    window.wsManager.registerHandler('period_deleted', function (data) {
        console.log('[WebSocket] Period deleted:', data);
        
        // Check if user is currently viewing the deleted period
        const urlParams = new URLSearchParams(window.location.search);
        const currentPeriod = urlParams.get('period');
        
        if (currentPeriod === data.data.period_start) {
            // User is viewing the deleted period, show modal and redirect
            // REMOVED currentUserId check - show to all tabs viewing this period
            if (window.GenericModal) {
                window.GenericModal.show({
                    title: window.MODAL_I18N?.warning || 'Period Deleted',
                    message: data.data.message || 'This period has been deleted or cleared by another user.',
                    allowHtml: false,
                    type: 'warning',
                    buttons: [{
                        text: window.MODAL_I18N?.ok || 'OK',
                        primary: true,
                        onClick: function() {
                            // Redirect to dashboard without period parameter
                            window.location.href = '/';
                        }
                    }]
                });
            } else {
                alert(data.data.message || 'This period has been deleted.');
                window.location.href = '/';
            }
        }
    });

    // v1.8.1 (T19): a period was created by someone else — refresh the
    // base period dropdown so the new period appears without a reload.
    // No currency-silo guard here on purpose: the period list is
    // family-wide and must update regardless of the viewer's active silo.
    window.wsManager.registerHandler('period_created', function (data) {
        console.log('[WebSocket] Period created:', data);

        const currentUserId = document.getElementById('base-config')?.dataset?.userId;
        const actorId = data.actor?.id;
        const isOwnAction = actorId && currentUserId && String(actorId) === String(currentUserId);
        if (isOwnAction) {
            // The creating client reloads the page through its own flow
            // (createPeriodForm submit handler).
            console.log('[WebSocket] Skipping period_created: own action');
            return;
        }
        refreshPeriodDropdown();
    });

    // v1.8.1 (T20): someone imported the previous period's data into the
    // current period. Clients viewing that period (silo-aware) reload so
    // the imported groups appear without manual action.
    window.wsManager.registerHandler('period_data_imported', function (data) {
        console.log('[WebSocket] Period data imported:', data);

        if (!broadcastMatchesActiveCurrency(data)) return;

        const currentUserId = document.getElementById('base-config')?.dataset?.userId;
        const actorId = data.actor?.id;
        const isOwnAction = actorId && currentUserId && String(actorId) === String(currentUserId);
        if (isOwnAction) {
            console.log('[WebSocket] Skipping period_data_imported: own action');
            return;
        }

        const urlParams = new URLSearchParams(window.location.search);
        const viewedPeriod = urlParams.get('period');
        // Copy always targets the current period: clients without an
        // explicit ?period= are viewing it on the dashboard.
        const viewingTargetPeriod = (viewedPeriod === data.data.period_start) || !viewedPeriod;
        if (viewingTargetPeriod) {
            console.log('[WebSocket] Reloading: viewing the imported period');
            window.location.reload();
        }
    });

    console.log('[WebSocket] Initialization complete');
}

// ===== 11. UI COMPONENTS (Sidebar, Period Dropdown) - Phase 4 =====
function initializeUIComponents() {
    /**
     * UI Components Manager - Replaces Alpine.js
     * Handles sidebar toggle and period dropdown
     */
    class UIComponents {
        constructor() {
            this.sidebarOpen = false;
            this.periodDropdownOpen = false;
            this.init();
        }

        init() {
            // Sidebar toggle buttons
            document.querySelector('[data-action="open-sidebar"]')?.addEventListener('click', () => {
                this.openSidebar();
            });

            document.querySelector('[data-action="close-sidebar"]')?.addEventListener('click', () => {
                this.closeSidebar();
            });

            // Period dropdown (delegated so it stays active after SMRouter header swaps)
            document.addEventListener('click', (e) => {
                const toggleBtn = e.target.closest('[data-action="toggle-period-dropdown"]');
                if (toggleBtn) {
                    this.togglePeriodDropdown();
                    return;
                }
                const container = e.target.closest('[data-dropdown-container="period"]');
                if (!container && this.periodDropdownOpen) {
                    this.closePeriodDropdown();
                }
            });

            console.log('[UIComponents] Initialized (Phase 4)');
        }

        openSidebar() {
            this.sidebarOpen = true;
            const sidebar = document.getElementById('mobile-sidebar');
            if (sidebar) {
                sidebar.classList.remove('-translate-x-full');
                sidebar.classList.add('translate-x-0');
            }
        }

        closeSidebar() {
            this.sidebarOpen = false;
            const sidebar = document.getElementById('mobile-sidebar');
            if (sidebar) {
                sidebar.classList.remove('translate-x-0');
                sidebar.classList.add('-translate-x-full');
            }
        }

        togglePeriodDropdown() {
            this.periodDropdownOpen = !this.periodDropdownOpen;
            const dropdown = document.getElementById('period-dropdown-menu');
            if (dropdown) {
                dropdown.classList.toggle('hidden', !this.periodDropdownOpen);
            }
        }

        closePeriodDropdown() {
            this.periodDropdownOpen = false;
            const dropdown = document.getElementById('period-dropdown-menu');
            if (dropdown) {
                dropdown.classList.add('hidden');
            }
        }
    }

    // Initialize and expose globally
    window.uiComponents = new UIComponents();
}

// ===== 12. IMAGE ERROR HANDLING (CSP Compliant) =====
/**
 * Handles image load errors via event delegation
 * Replaces inline onerror= handlers for CSP compliance
 * Uses data-hide-on-error and data-logo-fallback attributes
 */
function initializeImageErrorHandling() {
    // Use capture phase to catch error events before they bubble
    document.addEventListener('error', function (event) {
        // Only handle image errors
        if (event.target.tagName !== 'IMG') return;

        const img = event.target;

        // Check if this image should be hidden on error
        if (img.hasAttribute('data-hide-on-error')) {
            img.style.display = 'none';
            console.log('[ImageError] Hidden image due to load error:', img.src);

            // Check if we should show a fallback element
            if (img.hasAttribute('data-show-fallback')) {
                const fallback = img.nextElementSibling;
                if (fallback && fallback.hasAttribute('data-logo-fallback')) {
                    // Determine display type based on element
                    const displayType = fallback.tagName === 'DIV' ? 'flex' : 'block';
                    fallback.style.display = displayType;
                    console.log('[ImageError] Showing fallback element');
                }
            }
        }
    }, true); // Use capture phase

    console.log('[ImageError] Handler initialized (CSP compliant)');
}

// ===== UTILITY FUNCTIONS =====
function getCookie(name) {
    let cookieValue = null;
    if (document.cookie && document.cookie !== '') {
        const cookies = document.cookie.split(';');
        for (let i = 0; i < cookies.length; i++) {
            const cookie = cookies[i].trim();
            if (cookie.substring(0, name.length + 1) === (name + '=')) {
                cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                break;
            }
        }
    }
    return cookieValue;
}

console.log('[Base.js] Loaded successfully');
