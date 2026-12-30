/**
 * amazon_sync.js - Experimental Amazon Integration & Per-Card Queue UI (v1.9.0)
 * Version: 20261224-001 - Format last_synced_at in user timezone
 * Strictly CSP-compliant: external file, event delegation, no inline JS.
 */
(function () {
    'use strict';

    function csrf() {
        return window.getCookie ? window.getCookie('csrftoken') : '';
    }

    function escapeHtml(text) {
        return String(text == null ? '' : text)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function readJson(id, fallback) {
        const el = document.getElementById(id);
        if (!el) return fallback;
        try {
            return JSON.parse(el.textContent);
        } catch (e) {
            return fallback;
        }
    }

    function postJson(url, payload) {
        return fetch(url, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrf(),
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: JSON.stringify(payload || {})
        }).then(res => res.text().then(text => {
            let body = {};
            if (text) {
                try {
                    body = JSON.parse(text);
                } catch (e) {
                    return {
                        ok: false,
                        status: res.status,
                        body: { error: 'Server returned HTTP ' + res.status }
                    };
                }
            }
            return { ok: res.ok, status: res.status, body: body };
        }));
    }

    // ---------- Settings Tab ----------

    function initSettingsTab() {
        const cfgEl = document.getElementById('amazon-config');
        if (!cfgEl) return;
        const cfg = cfgEl.dataset;
        const i18n = readJson('amazon-i18n-json', {});
        const members = readJson('amazon-members-json', []);
        const cards = readJson('amazon-cards-json', []);

        const toggleEl = document.getElementById('amazon-experimental-toggle');
        if (toggleEl) {
            toggleEl.addEventListener('change', function () {
                postJson(cfg.urlToggleExperimental, { enabled: toggleEl.checked })
                    .then(({ body }) => {
                        if (body.error) {
                            toggleEl.checked = !toggleEl.checked;
                            window.GenericModal.alert(body.error);
                        }
                    })
                    .catch(() => {
                        toggleEl.checked = !toggleEl.checked;
                        window.GenericModal.alert(i18n.errorNetwork || 'Network error.');
                    });
            });
        }

        let cachedConnections = [];

        function setBusy(connId, message) {
            const banner = document.getElementById('amazon-live-status');
            const bannerText = document.getElementById('amazon-live-status-text');
            if (banner && bannerText) {
                if (message) {
                    bannerText.textContent = message;
                    banner.classList.remove('hidden');
                } else {
                    bannerText.textContent = '';
                    banner.classList.add('hidden');
                }
            }
            const scope = connId
                ? (document.querySelector('[data-conn-id="' + connId + '"]') || document)
                : document;
            scope.querySelectorAll('[data-amz-action]').forEach(el => {
                el.disabled = !!message;
                el.classList.toggle('opacity-50', !!message);
            });
        }

        function httpErrorMessage(status, body) {
            if (body && body.error) return body.error;
            const tpl = i18n.serverHttpError || 'Server error (HTTP {status}). Check the server logs or try again.';
            return tpl.replace('{status}', String(status || ''));
        }

        function loadAmazonData() {
            fetch(cfg.urlList, { headers: { 'X-Requested-With': 'XMLHttpRequest' } })
                .then(res => res.json())
                .then(data => {
                    if (data.status !== 'success') return;
                    cachedConnections = data.connections || [];
                    renderConnections(cachedConnections);
                    renderUnmatched(data.unmatched_items || []);
                })
                .catch(() => {});
        }

        function statusBadge(status, label) {
            const map = {
                OK: 'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-300',
                AUTH_EXPIRED: 'bg-red-100 text-red-800 dark:bg-red-900/40 dark:text-red-300',
                OTP_REQUIRED: 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300',
                CAPTCHA_REQUIRED: 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300',
                ERROR: 'bg-red-100 text-red-800 dark:bg-red-900/40 dark:text-red-300'
            };
            const cls = map[status] || 'bg-slate-100 text-slate-700 dark:bg-gray-700 dark:text-gray-300';
            return '<span class="px-2 py-0.5 rounded-full text-[11px] font-semibold ' + cls + '">' + escapeHtml(label || status) + '</span>';
        }

        function renderConnections(conns) {
            const container = document.getElementById('amazon-connections-list');
            if (!container) return;
            if (!conns.length) {
                container.innerHTML = '<p class="text-xs text-gray-500">' + escapeHtml(i18n.noConnections || 'No Amazon accounts connected yet.') + '</p>';
                return;
            }
            container.innerHTML = conns.map(c => {
                const autoBadge = c.auto_sync_enabled
                    ? '<span class="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300">' + escapeHtml(i18n.autoSyncOn || 'Auto-Sync ON') + '</span>'
                    : '<span class="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-slate-100 text-slate-600 dark:bg-gray-700 dark:text-gray-300">' + escapeHtml(i18n.autoSyncOff || 'Manual Only') + '</span>';
                const reloginBadge = c.has_credentials
                    ? (c.has_totp
                        ? '<span class="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-blue-100 text-blue-800 dark:bg-blue-900/40 dark:text-blue-300">' + escapeHtml(i18n.autoReloginTotp || 'Auto-Relogin (2FA)') + '</span>'
                        : '<span class="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-indigo-100 text-indigo-800 dark:bg-indigo-900/40 dark:text-indigo-300">' + escapeHtml(i18n.autoReloginCreds || 'Credentials Saved') + '</span>')
                    : '';
                return '<div class="p-4 rounded-lg border border-gray-200 dark:border-gray-700 flex flex-col gap-3" data-conn-id="' + c.id + '">' +
                '<div class="flex flex-wrap items-center justify-between gap-2">' +
                '<div>' +
                '<div class="font-semibold text-[#0d171b] dark:text-white flex flex-wrap items-center gap-2">' +
                escapeHtml(c.label) + ' ' + statusBadge(c.last_sync_status, c.last_sync_status_label) + ' ' + autoBadge + ' ' + reloginBadge +
                '</div>' +
                '<div class="text-xs text-gray-500 dark:text-gray-400">' +
                escapeHtml(c.amazon_domain) + ' • ' + escapeHtml(c.currency) +
                (c.member_name ? ' • ' + escapeHtml(c.member_name) : '') +
                (c.last_synced_at ? ' • Last sync: ' + escapeHtml(
                    typeof formatTimestampInUserTimezone === 'function'
                        ? formatTimestampInUserTimezone(c.last_synced_at)
                        : c.last_synced_at.slice(0, 16).replace('T', ' ')
                ) : '') +
                '</div>' +
                (c.last_error_message ? '<div class="text-xs text-red-600 dark:text-red-400 mt-1">' + escapeHtml(c.last_error_message) + '</div>' : '') +
                '</div>' +
                '<div class="flex flex-wrap gap-1.5">' +
                '<button type="button" data-amz-action="login" data-conn-id="' + c.id + '" class="px-2.5 py-1 rounded border border-primary text-primary text-xs font-medium hover:bg-primary/10">' + escapeHtml(i18n.loginServerSide || 'Server Login (Auto)') + '</button>' +
                '<button type="button" data-amz-action="sync" data-conn-id="' + c.id + '" class="px-2.5 py-1 rounded bg-green-600 text-white text-xs hover:bg-green-700">' + escapeHtml(i18n.syncNow || 'Sync Now') + '</button>' +
                '<button type="button" data-amz-action="test" data-conn-id="' + c.id + '" class="px-2.5 py-1 rounded border border-blue-400 text-blue-600 dark:text-blue-400 text-xs hover:bg-blue-50 dark:hover:bg-blue-900/20">' + escapeHtml(i18n.testConnection || 'Test') + '</button>' +
                '<button type="button" data-amz-action="edit" data-conn-id="' + c.id + '" class="px-2.5 py-1 rounded border border-gray-300 dark:border-gray-600 text-xs hover:bg-gray-100 dark:hover:bg-gray-700">' + escapeHtml(i18n.edit || 'Edit') + '</button>' +
                '<button type="button" data-amz-action="cookies" data-conn-id="' + c.id + '" class="px-2.5 py-1 rounded border border-gray-300 dark:border-gray-600 text-gray-600 dark:text-gray-300 text-xs hover:bg-gray-100 dark:hover:bg-gray-700">' + escapeHtml(i18n.cookiesFallback || 'Cookies (Fallback)') + '</button>' +
                '<button type="button" data-amz-action="delete" data-conn-id="' + c.id + '" class="px-2.5 py-1 rounded text-red-600 dark:text-red-400 text-xs hover:bg-red-50 dark:hover:bg-red-900/20">' + escapeHtml(i18n.delete || 'Delete') + '</button>' +
                '</div></div></div>';
            }).join('');
        }

        function renderUnmatched(items) {
            const container = document.getElementById('amazon-unmatched-list');
            if (!container) return;
            if (!items.length) {
                container.innerHTML = '<p class="text-xs text-gray-500">' + escapeHtml(i18n.noUnmatched || 'No unmapped payment methods.') + '</p>';
                return;
            }
            const cardOpts = cards.map(c =>
                '<option value="' + c.id + '" data-currency="' + escapeHtml(c.currency) + '">' + escapeHtml(c.name + ' (' + c.currency + ')') + '</option>'
            ).join('');
            container.innerHTML = items.map(it =>
                '<div class="p-3 rounded-lg border border-amber-200 dark:border-amber-800 bg-amber-50/40 dark:bg-amber-900/10 flex flex-col lg:flex-row lg:items-center justify-between gap-2">' +
                '<div class="text-xs">' +
                '<div class="font-semibold text-[#0d171b] dark:text-white">' + escapeHtml(it.raw_payment_method || 'Unknown payment') + '</div>' +
                '<div class="text-gray-600 dark:text-gray-400">#' + escapeHtml(it.order_number) + ' • ' + escapeHtml(it.transaction_date) + ' • ' + escapeHtml(it.amount) + ' ' + escapeHtml(it.currency) + '</div>' +
                '</div>' +
                '<div class="flex flex-wrap items-center gap-1.5">' +
                '<select data-map-card-for="' + it.id + '" class="text-xs border rounded p-1 bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600"><option value="">— Card —</option>' + cardOpts + '</select>' +
                '<button type="button" data-amz-map="CREDIT_CARD" data-conn-id="' + it.connection_id + '" data-raw-label="' + escapeHtml(it.raw_payment_method) + '" data-brand="' + escapeHtml(it.parsed_brand) + '" data-last4="' + escapeHtml(it.parsed_last4) + '" data-item-id="' + it.id + '" class="px-2 py-1 rounded bg-primary text-white text-xs">Card</button>' +
                '<button type="button" data-amz-map="DEBIT" data-conn-id="' + it.connection_id + '" data-raw-label="' + escapeHtml(it.raw_payment_method) + '" class="px-2 py-1 rounded bg-amber-600 text-white text-xs">Debit</button>' +
                '<button type="button" data-amz-map="IGNORE" data-conn-id="' + it.connection_id + '" data-raw-label="' + escapeHtml(it.raw_payment_method) + '" class="px-2 py-1 rounded border border-gray-300 dark:border-gray-600 text-xs">Ignore</button>' +
                '</div></div>'
            ).join('');
        }

        function openConnectionModal(existingConn) {
            const isEdit = !!existingConn;
            const curDomain = isEdit ? existingConn.amazon_domain : 'amazon.ca';
            const curMember = isEdit ? existingConn.member_id : null;
            const curDays = isEdit ? existingConn.lookback_days : 30;
            const curAuto = isEdit ? !!existingConn.auto_sync_enabled : true;
            const memberOpts = members.map(m =>
                '<option value="' + m.id + '"' + (curMember === m.id ? ' selected' : '') + '>' + escapeHtml(m.name) + '</option>'
            ).join('');
            window.GenericModal.show({
                type: 'info',
                title: isEdit ? (i18n.editConnection || 'Edit Amazon Connection') : (i18n.addConnection || 'Add Amazon Connection'),
                message:
                    '<div class="space-y-3 text-left">' +
                    '<div><label class="block text-xs font-medium mb-1">' + escapeHtml(i18n.label || 'Label') + '</label>' +
                    '<input id="amz-conn-label" type="text" value="' + escapeHtml(isEdit ? existingConn.label : '') + '" class="w-full border rounded p-2 bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600"></div>' +
                    '<div><label class="block text-xs font-medium mb-1">' + escapeHtml(i18n.domain || 'Amazon Region') + '</label>' +
                    '<select id="amz-conn-domain" class="w-full border rounded p-2 bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600">' +
                    '<option value="amazon.ca"' + (curDomain === 'amazon.ca' ? ' selected' : '') + '>amazon.ca (CAD)</option>' +
                    '<option value="amazon.com"' + (curDomain === 'amazon.com' ? ' selected' : '') + '>amazon.com (USD)</option>' +
                    '<option value="amazon.com.br"' + (curDomain === 'amazon.com.br' ? ' selected' : '') + '>amazon.com.br (BRL)</option>' +
                    '</select></div>' +
                    '<div><label class="block text-xs font-medium mb-1">' + escapeHtml(i18n.defaultMember || 'Default Member') + '</label>' +
                    '<select id="amz-conn-member" class="w-full border rounded p-2 bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600">' + memberOpts + '</select></div>' +
                    '<div><label class="block text-xs font-medium mb-1">' + escapeHtml(i18n.lookbackDays || 'Lookback Days') + '</label>' +
                    '<input id="amz-conn-days" type="number" min="1" max="365" value="' + escapeHtml(curDays) + '" class="w-full border rounded p-2 bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600"></div>' +
                    '<label class="flex items-center gap-2 text-xs"><input id="amz-conn-autosync" type="checkbox"' + (curAuto ? ' checked' : '') + '> ' + escapeHtml(i18n.autoSync || 'Daily automatic sync') + '</label>' +
                    '</div>',
                buttons: [
                    {
                        text: i18n.save || 'Save',
                        primary: true,
                        onClick: function () {
                            const payload = {
                                label: document.getElementById('amz-conn-label').value.trim(),
                                amazon_domain: document.getElementById('amz-conn-domain').value,
                                member_id: document.getElementById('amz-conn-member').value,
                                lookback_days: document.getElementById('amz-conn-days').value,
                                auto_sync_enabled: document.getElementById('amz-conn-autosync').checked
                            };
                            if (isEdit) payload.id = existingConn.id;
                            postJson(cfg.urlSave, payload)
                                .then(({ ok, status, body }) => {
                                    if (!ok || body.error) window.GenericModal.alert(httpErrorMessage(status, body));
                                    else loadAmazonData();
                                })
                                .catch(() => window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.'));
                        }
                    },
                    { text: i18n.cancel || 'Cancel', primary: false }
                ]
            });
        }

        const addBtn = document.getElementById('amazon-add-conn-btn');
        if (addBtn) {
            addBtn.addEventListener('click', function () {
                openConnectionModal(null);
            });
        }

        const rematchBtn = document.getElementById('amazon-rematch-btn');
        if (rematchBtn) {
            rematchBtn.addEventListener('click', function () {
                rematchBtn.disabled = true;
                setBusy(null, i18n.rematching || 'Re-linking unmapped Amazon purchases to your cards...');
                postJson(cfg.urlRematch, {})
                    .then(({ ok, status, body }) => {
                        if (!ok || body.error) {
                            window.GenericModal.alert(httpErrorMessage(status, body));
                            return;
                        }
                        const s = body.summary || {};
                        if (!s.checked) {
                            window.GenericModal.alert(i18n.rematchNone || 'No unmapped Amazon items found to re-link.');
                            return;
                        }
                        const tpl = i18n.rematchDone || 'Re-link finished — Matched: {rematched}, Imported: {imported}, Queued: {queued}, Conflicts: {conflicts}, Still unmapped: {unmatched}';
                        window.GenericModal.alert(
                            tpl.replace('{rematched}', String(s.rematched || 0))
                               .replace('{imported}', String(s.imported || 0))
                               .replace('{queued}', String(s.queued_last_closed || 0))
                               .replace('{conflicts}', String(s.conflicts || 0))
                               .replace('{unmatched}', String(s.still_unmatched || 0))
                        );
                    })
                    .catch(() => {
                        window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.');
                    })
                    .finally(() => {
                        rematchBtn.disabled = false;
                        setBusy(null, '');
                        loadAmazonData();
                    });
            });
        }

        document.addEventListener('click', function (ev) {
            const btn = ev.target.closest('[data-amz-action]');
            if (btn) {
                const action = btn.dataset.amzAction;
                const connId = btn.dataset.connId;
                if (action === 'edit') {
                    const existing = cachedConnections.find(c => String(c.id) === String(connId));
                    if (existing) openConnectionModal(existing);
                } else if (action === 'delete') {
                    window.GenericModal.confirm(i18n.confirmDelete || 'Delete this Amazon connection?').then(ok => {
                        if (!ok) return;
                        postJson(cfg.urlDeleteBase.replace('/0/', '/' + connId + '/'), {})
                            .then(({ ok: resOk, status, body }) => {
                                if (!resOk || body.error) window.GenericModal.alert(httpErrorMessage(status, body));
                                loadAmazonData();
                            })
                            .catch(() => window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.'));
                    });
                } else if (action === 'cookies') {
                    const conn = cachedConnections.find(c => String(c.id) === String(connId));
                    const domain = (conn && conn.amazon_domain) || 'amazon.ca';
                    const amazonUrl = 'https://www.' + domain + '/gp/css/order-history';
                    window.GenericModal.show({
                        type: 'info',
                        title: i18n.importCookies || 'Import Cookies',
                        message:
                            '<div class="space-y-3 text-left">' +
                            '<div class="p-2.5 rounded-lg bg-slate-50 dark:bg-gray-900/50 border border-slate-200 dark:border-gray-700 text-[11px] text-gray-600 dark:text-gray-300 space-y-1.5">' +
                            '<p>' + escapeHtml(i18n.cookiesStep1 || 'Option 1 (No extension): Open Amazon, press F12 → Network → reload → right-click the first Amazon request → Copy as cURL → click Paste below.') + '</p>' +
                            '<p>' + escapeHtml(i18n.cookiesStep2 || 'Option 2 (2 clicks): Open Amazon → Cookie-Editor extension → Export → JSON → click Paste below.') + '</p>' +
                            '</div>' +
                            '<div class="flex flex-wrap items-center gap-1.5">' +
                            '<a href="' + escapeHtml(amazonUrl) + '" target="_blank" rel="noopener noreferrer" class="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-200 text-xs font-medium hover:bg-amber-200 dark:hover:bg-amber-900/60">' +
                            '<span class="material-symbols-outlined text-sm">open_in_new</span>' +
                            '<span>' + escapeHtml(i18n.openAmazon || 'Open') + ' ' + escapeHtml(domain) + '</span></a>' +
                            '<button type="button" id="amz-paste-cookies-btn" class="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-primary/10 text-primary text-xs font-medium hover:bg-primary/20">' +
                            '<span class="material-symbols-outlined text-sm">content_paste</span>' +
                            '<span>' + escapeHtml(i18n.pasteClipboard || 'Paste from Clipboard') + '</span></button>' +
                            '<label for="amz-upload-cookies-file" id="amz-upload-cookies-btn" class="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-gray-300 dark:border-gray-600 text-xs font-medium cursor-pointer hover:bg-gray-100 dark:hover:bg-gray-700">' +
                            '<span class="material-symbols-outlined text-sm">upload_file</span>' +
                            '<span>' + escapeHtml(i18n.uploadFile || 'Upload .json / .txt') + '</span></label>' +
                            '<input type="file" id="amz-upload-cookies-file" accept=".json,.txt,text/plain,application/json" class="hidden">' +
                            '</div>' +
                            '<p id="amz-cookies-feedback" class="hidden text-xs text-green-600 dark:text-green-400 font-medium"></p>' +
                            '<textarea id="amz-cookies-json" rows="5" class="w-full border rounded p-2 text-xs font-mono bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600" placeholder="' + escapeHtml(i18n.cookiesAutoDetectHint || i18n.cookiesPlaceholder || '') + '"></textarea>' +
                            '</div>',
                        buttons: [
                            {
                                text: i18n.save || 'Save',
                                primary: true,
                                onClick: function () {
                                    const cookiesPayload = (document.getElementById('amz-cookies-json').value || '').trim();
                                    if (!cookiesPayload) {
                                        window.GenericModal.alert(i18n.cookiesEmpty || 'Please paste cookies or upload a file first.');
                                        return;
                                    }
                                    postJson(cfg.urlCookiesBase.replace('/0/', '/' + connId + '/'), {
                                        cookies_json: cookiesPayload
                                    })
                                        .then(({ ok, status, body }) => {
                                            if (!ok || body.error) {
                                                window.GenericModal.alert(httpErrorMessage(status, body));
                                            } else {
                                                const tpl = i18n.cookiesSavedCount || i18n.cookiesSaved || 'Saved {count} Amazon cookies!';
                                                window.GenericModal.alert(tpl.replace('{count}', String(body.cookies_count || 0)));
                                            }
                                            loadAmazonData();
                                        })
                                        .catch(() => window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.'));
                                }
                            },
                            { text: i18n.cancel || 'Cancel', primary: false }
                        ]
                    });
                    const pasteBtn = document.getElementById('amz-paste-cookies-btn');
                    const fileInput = document.getElementById('amz-upload-cookies-file');
                    const feedbackEl = document.getElementById('amz-cookies-feedback');
                    const textEl = document.getElementById('amz-cookies-json');
                    function showCookieFeedback(msg, isError) {
                        if (!feedbackEl) return;
                        feedbackEl.textContent = msg;
                        feedbackEl.classList.remove('hidden', 'text-green-600', 'dark:text-green-400', 'text-red-600', 'dark:text-red-400');
                        feedbackEl.classList.add(isError ? 'text-red-600' : 'text-green-600', isError ? 'dark:text-red-400' : 'dark:text-green-400');
                    }
                    if (pasteBtn && textEl) {
                        pasteBtn.addEventListener('click', function () {
                            if (!navigator.clipboard || !navigator.clipboard.readText) {
                                showCookieFeedback(i18n.clipboardError || 'Could not read clipboard automatically. Press Ctrl+V inside the box below.', true);
                                textEl.focus();
                                return;
                            }
                            navigator.clipboard.readText().then(clipText => {
                                if (!clipText || !clipText.trim()) {
                                    showCookieFeedback(i18n.cookiesEmpty || 'Please paste cookies or upload a file first.', true);
                                    return;
                                }
                                textEl.value = clipText;
                                showCookieFeedback(i18n.cookiesPasted || 'Pasted from clipboard! Click Save to import.', false);
                            }).catch(() => {
                                showCookieFeedback(i18n.clipboardError || 'Could not read clipboard automatically. Press Ctrl+V inside the box below.', true);
                                textEl.focus();
                            });
                        });
                    }
                    if (fileInput && textEl) {
                        fileInput.addEventListener('change', function () {
                            const file = fileInput.files && fileInput.files[0];
                            if (!file) return;
                            const reader = new FileReader();
                            reader.onload = function (loadEv) {
                                textEl.value = String((loadEv.target && loadEv.target.result) || '');
                                showCookieFeedback(i18n.cookiesFileLoaded || 'File loaded. Click Save to import.', false);
                            };
                            reader.readAsText(file);
                        });
                    }
                } else if (action === 'login') {
                    window.GenericModal.show({
                        type: 'info',
                        title: i18n.loginCredentials || 'Login with Password',
                        message:
                            '<div class="space-y-2 text-left">' +
                            '<div><label class="block text-xs font-medium">' + escapeHtml(i18n.email || 'Email') + '</label><input id="amz-login-email" type="email" class="w-full border rounded p-2 text-sm bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600"></div>' +
                            '<div><label class="block text-xs font-medium">' + escapeHtml(i18n.password || 'Password') + '</label><input id="amz-login-password" type="password" class="w-full border rounded p-2 text-sm bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600"></div>' +
                            '<label class="flex items-center gap-2 text-xs"><input id="amz-login-save" type="checkbox" checked> ' + escapeHtml(i18n.saveCredentials || 'Save encrypted credentials') + '</label>' +
                            '</div>',
                        buttons: [
                            {
                                text: i18n.loginCredentials || 'Login',
                                primary: true,
                                onClick: function () {
                                    const email = (document.getElementById('amz-login-email').value || '').trim();
                                    const password = document.getElementById('amz-login-password').value || '';
                                    const saveCredentials = document.getElementById('amz-login-save').checked;
                                    if (!email || !password) {
                                        window.GenericModal.alert(i18n.emailPasswordRequired || 'Please enter your Amazon email and password.');
                                        return;
                                    }
                                    setBusy(connId, i18n.loggingIn || 'Signing in to Amazon on the server (this may take up to 45 seconds)...');
                                    postJson(cfg.urlLoginBase.replace('/0/', '/' + connId + '/'), {
                                        email: email,
                                        password: password,
                                        otp_secret: '',
                                        save_credentials: saveCredentials
                                    }).then(({ status, body }) => {
                                        if (body.status === 'OTP_REQUIRED' && body.challenge_token) {
                                            function openOtpModal(challengeToken, promptHint) {
                                                window.GenericModal.show({
                                                    type: 'info',
                                                    title: i18n.otpTitle || 'Enter OTP Code',
                                                    message:
                                                        '<div class="text-left space-y-2">' +
                                                        (promptHint ? '<p class="text-xs text-amber-600 dark:text-amber-400 font-medium">' + escapeHtml(promptHint) + '</p>' : '') +
                                                        '<p class="text-xs">' + escapeHtml(i18n.otpLabel || 'Amazon is waiting for your 6-digit code right now. Enter it below:') + '</p>' +
                                                        '<input id="amz-otp-code" type="text" inputmode="numeric" autocomplete="one-time-code" class="w-full border rounded p-2 text-center tracking-widest bg-white dark:bg-gray-700 border-gray-300 dark:border-gray-600"></div>',
                                                    buttons: [
                                                        {
                                                            text: i18n.save || 'Verify',
                                                            primary: true,
                                                            onClick: function () {
                                                                const otpCode = document.getElementById('amz-otp-code').value;
                                                                setBusy(connId, i18n.verifyingOtp || 'Verifying OTP code with Amazon...');
                                                                postJson(cfg.urlOtpBase.replace('/0/', '/' + connId + '/'), {
                                                                    challenge_token: challengeToken,
                                                                    otp_code: otpCode
                                                                }).then(({ status: otpStatus, body: otpBody }) => {
                                                                    if (otpBody.status === 'OK') {
                                                                        window.GenericModal.alert(i18n.loginSuccess || 'Connected to Amazon successfully!');
                                                                    } else if (otpBody.status === 'OTP_REQUIRED' && otpBody.challenge_token) {
                                                                        openOtpModal(otpBody.challenge_token, otpBody.error || '');
                                                                    } else {
                                                                        window.GenericModal.alert(httpErrorMessage(otpStatus, otpBody));
                                                                    }
                                                                }).catch(() => {
                                                                    window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.');
                                                                }).finally(() => {
                                                                    setBusy(connId, '');
                                                                    loadAmazonData();
                                                                });
                                                            }
                                                        },
                                                        { text: i18n.cancel || 'Cancel', primary: false }
                                                    ]
                                                });
                                            }
                                            openOtpModal(body.challenge_token, '');
                                        } else if (body.status === 'OK') {
                                            window.GenericModal.alert(i18n.loginSuccess || 'Connected to Amazon successfully!');
                                        } else {
                                            window.GenericModal.alert(httpErrorMessage(status, body));
                                        }
                                    }).catch(() => {
                                        window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.');
                                    }).finally(() => {
                                        setBusy(connId, '');
                                        loadAmazonData();
                                    });
                                }
                            },
                            { text: i18n.cancel || 'Cancel', primary: false }
                        ]
                    });
                } else if (action === 'test') {
                    setBusy(connId, i18n.testingConnection || 'Testing Amazon session...');
                    postJson(cfg.urlTestBase.replace('/0/', '/' + connId + '/'), {})
                        .then(({ status, body }) => {
                            window.GenericModal.alert(body.status === 'OK' ? (i18n.sessionValid || 'Amazon session is valid!') : httpErrorMessage(status, body));
                        })
                        .catch(() => {
                            window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.');
                        })
                        .finally(() => {
                            setBusy(connId, '');
                            loadAmazonData();
                        });
                } else if (action === 'sync') {
                    const showSyncResult = (status, body) => {
                        if (body.status === 'OK' && body.summary) {
                            const s = body.summary;
                            window.GenericModal.alert(
                                'Sync OK — Imported: ' + (s.imported || 0) +
                                ', Queued: ' + (s.queued_last_closed || 0) +
                                ', Conflicts: ' + (s.conflicts || 0) +
                                ', Refunded: ' + (s.refunded || 0) +
                                ', Unmapped: ' + (s.unmatched || 0)
                            );
                        } else {
                            window.GenericModal.alert(httpErrorMessage(status, body));
                        }
                    };

                    const pollSyncTask = (taskId, attemptsLeft) => {
                        if (attemptsLeft <= 0) {
                            window.GenericModal.alert(i18n.errorNetwork || 'Sync timed out. Please refresh to check status.');
                            setBusy(connId, '');
                            loadAmazonData();
                            return;
                        }
                        setTimeout(() => {
                            fetch('/api/amazon/sync-status/' + encodeURIComponent(taskId) + '/', {
                                headers: { 'X-Requested-With': 'XMLHttpRequest' }
                            })
                                .then(r => r.json().then(b => ({ status: r.status, body: b })))
                                .then(({ status, body }) => {
                                    if (body && body.status === 'PENDING') {
                                        pollSyncTask(taskId, attemptsLeft - 1);
                                        return;
                                    }
                                    showSyncResult(status, body || {});
                                    setBusy(connId, '');
                                    loadAmazonData();
                                })
                                .catch(() => {
                                    window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.');
                                    setBusy(connId, '');
                                    loadAmazonData();
                                });
                        }, 2000);
                    };

                    setBusy(connId, i18n.syncingNow || 'Syncing orders from Amazon...');
                    postJson(cfg.urlSyncBase.replace('/0/', '/' + connId + '/'), {})
                        .then(({ status, body }) => {
                            if (body && body.status === 'QUEUED' && body.task_id) {
                                pollSyncTask(body.task_id, 45);
                                return;
                            }
                            showSyncResult(status, body || {});
                            setBusy(connId, '');
                            loadAmazonData();
                        })
                        .catch(() => {
                            window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.');
                            setBusy(connId, '');
                            loadAmazonData();
                        });
                }
            }

            const mapBtn = ev.target.closest('[data-amz-map]');
            if (mapBtn) {
                const targetType = mapBtn.dataset.amzMap;
                const itemId = mapBtn.dataset.itemId;
                const cardSelect = itemId ? document.querySelector('[data-map-card-for="' + itemId + '"]') : null;
                const payload = {
                    connection_id: mapBtn.dataset.connId,
                    raw_label: mapBtn.dataset.rawLabel,
                    target_type: targetType,
                    card_brand: mapBtn.dataset.brand || '',
                    card_last4: mapBtn.dataset.last4 || ''
                };
                if (targetType === 'CREDIT_CARD') {
                    if (!cardSelect || !cardSelect.value) {
                        window.GenericModal.alert('Please select a credit card first.');
                        return;
                    }
                    payload.card_id = cardSelect.value;
                    payload.update_card_identifier = !!payload.card_last4;
                }
                postJson(cfg.urlMapPayment, payload)
                    .then(({ ok, status, body }) => {
                        if (!ok || body.error) window.GenericModal.alert(httpErrorMessage(status, body));
                        loadAmazonData();
                    })
                    .catch(() => window.GenericModal.alert(i18n.errorNetwork || 'Network error. Please try again.'));
            }
        });

        loadAmazonData();
    }

    // ---------- Per-Card Amazon Pending Queue ----------

    function initCardQueue() {
        const listEl = document.getElementById('amazon-card-queue-list');
        if (!listEl) return;
        const baseUrl = listEl.dataset.urlResolveBase;
        listEl.addEventListener('click', function (ev) {
            const btn = ev.target.closest('[data-amazon-queue-action]');
            if (!btn) return;
            const itemId = btn.dataset.itemId;
            const action = btn.dataset.amazonQueueAction;
            const payload = { action: action };
            if (action === 'approve_import') {
                const instInput = document.querySelector('[data-installments-input="' + itemId + '"]');
                if (instInput) payload.installments_total = instInput.value;
            }
            btn.disabled = true;
            postJson(baseUrl.replace('/0/', '/' + itemId + '/'), payload)
                .then(({ body }) => {
                    if (body.error) {
                        btn.disabled = false;
                        window.GenericModal.alert(body.error);
                        return;
                    }
                    const row = document.getElementById('amazon-queue-item-' + itemId);
                    if (row) row.remove();
                    if (!listEl.querySelector('[data-queue-item-id]')) {
                        const panel = document.getElementById('amazon-card-queue-panel');
                        if (panel) panel.remove();
                    }
                })
                .catch(() => {
                    btn.disabled = false;
                    window.GenericModal.alert('Network error.');
                });
        });
    }

    document.addEventListener('DOMContentLoaded', function () {
        initSettingsTab();
        initCardQueue();
    });
})();
