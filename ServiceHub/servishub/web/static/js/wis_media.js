(function (window, document) {
    'use strict';

    const WIS = window.WIS;
    if (!WIS) {
        return;
    }

    const esc = WIS.escapeHtml;
    const icon = WIS.icon;
    const fmtBytes = WIS.formatBytes;
    const fmtDateTime = WIS.formatDateTime;
    const showToast = WIS.showToast;
    const copyText = WIS.copyText;

    const state = {
        initialized: false,
        isoInfo: null,
        payloadMeta: null,
        payloadError: '',
        usbDevices: [],
        selectedDevicePath: '',
        confirmWipe: false,
        isBurning: false,
        burnSource: null,
        burnProgress: null
    };

    function formatIsoSize(info) {
        if (info.size_bytes !== undefined && info.size_bytes !== null && Number(info.size_bytes) > 0) {
            return fmtBytes(Number(info.size_bytes));
        }
        if (info.size_mb !== undefined && info.size_mb !== null && Number(info.size_mb) > 0) {
            const mb = Number(info.size_mb);
            return mb >= 1024 ? (mb / 1024).toFixed(2) + ' GB (' + mb.toFixed(0) + ' MB)' : mb.toFixed(1) + ' MB';
        }
        return '-';
    }

    function renderIsoCard() {
        const card = document.getElementById('wis-iso-card');
        if (!card) return;
        const info = state.isoInfo;
        if (!info) {
            card.innerHTML =
                '<div class="panel-header"><div class="panel-title">' + icon('media', 16) + '<span>WIS Master ISO</span></div></div>' +
                '<div class="panel-body"><div class="skeleton" style="height:120px;"></div></div>';
            return;
        }

        const available = Boolean(info.available);
        const sha = info.sha256 || '';
        const badgeHtml = available
            ? '<span class="badge badge-success">' + icon('check', 12) + ' Dostupno</span>'
            : '<span class="badge badge-danger">' + icon('close', 12) + ' Nije pronađeno</span>';

        const dlHtml = available
            ? '<a class="btn btn-primary btn-sm" href="/api/wis/iso/download" download>' + icon('download', 14) + '<span>Preuzmi ISO</span></a>'
            : '<button type="button" class="btn btn-secondary btn-sm" disabled>' + icon('download', 14) + '<span>ISO nije dostupan</span></button>';

        card.innerHTML =
            '<div class="panel-header" style="flex-wrap:wrap; gap:8px;">' +
                '<div class="panel-title">' + icon('media', 16) + '<span>WIS Master ISO</span> ' + badgeHtml + '</div>' +
                '<div style="display:flex; gap:8px;">' +
                    '<button type="button" class="btn btn-secondary btn-sm" id="wis-iso-refresh-btn">' + icon('refresh', 14) + '<span>Osveži</span></button>' +
                    dlHtml +
                '</div>' +
            '</div>' +
            '<div class="panel-body">' +
                '<div class="kv-grid">' +
                    '<div class="kv-item"><div class="kv-label">Naziv datoteke</div><div class="kv-val mono">' + esc(info.filename || '-') + '</div></div>' +
                    '<div class="kv-item"><div class="kv-label">Verzija</div><div class="kv-val mono">' + esc(info.version ? 'v' + info.version : '-') + '</div></div>' +
                    '<div class="kv-item"><div class="kv-label">Veličina</div><div class="kv-val tabular-nums">' + esc(formatIsoSize(info)) + '</div></div>' +
                    '<div class="kv-item"><div class="kv-label">Datum izmene</div><div class="kv-val mono">' + esc(info.modified_at ? fmtDateTime(info.modified_at) : '-') + '</div></div>' +
                    '<div class="kv-item" style="grid-column:1 / -1;">' +
                        '<div class="kv-label">SHA-256 kontrolni zbir</div>' +
                        '<div class="kv-val mono" style="display:flex; align-items:center; justify-content:space-between; gap:8px; word-break:break-all;">' +
                            '<span>' + esc(sha || 'Nije izračunato') + '</span>' +
                            (sha ? '<button type="button" class="btn btn-ghost btn-sm" id="wis-iso-copy-sha">' + icon('copy', 14) + '<span>Kopiraj</span></button>' : '') +
                        '</div>' +
                    '</div>' +
                    '<div class="kv-item" style="grid-column:1 / -1;">' +
                        '<div class="kv-label">Putanja na serveru</div>' +
                        '<div class="kv-val mono" style="word-break:break-all;">' + esc(info.path || '-') + '</div>' +
                    '</div>' +
                '</div>' +
            '</div>';

        const refreshBtn = document.getElementById('wis-iso-refresh-btn');
        if (refreshBtn) refreshBtn.addEventListener('click', loadIsoInfo);
        const copyBtn = document.getElementById('wis-iso-copy-sha');
        if (copyBtn && sha) {
            copyBtn.addEventListener('click', function () {
                copyText(sha, 'SHA-256');
            });
        }
    }

    function renderPayloadCard() {
        const card = document.getElementById('wis-payload-card');
        if (!card) return;

        if (!state.payloadMeta && !state.payloadError) {
            card.innerHTML =
                '<div class="panel-header"><div class="panel-title">' + icon('shield', 16) + '<span>Aktivna WIS Payload Verzija</span></div></div>' +
                '<div class="panel-body"><div class="skeleton" style="height:100px;"></div></div>';
            return;
        }

        if (state.payloadError) {
            card.innerHTML =
                '<div class="panel-header">' +
                    '<div class="panel-title">' + icon('shield', 16) + '<span>Aktivna WIS Payload Verzija</span> <span class="badge badge-danger">Nedostupno</span></div>' +
                    '<button type="button" class="btn btn-secondary btn-sm" id="wis-payload-refresh-btn">' + icon('refresh', 14) + '<span>Osveži</span></button>' +
                '</div>' +
                '<div class="panel-body"><div class="callout callout-warning">' + icon('alert', 16) + '<span>' + esc(state.payloadError) + '</span></div></div>';
            const rfErr = document.getElementById('wis-payload-refresh-btn');
            if (rfErr) rfErr.addEventListener('click', loadPayloadVersion);
            return;
        }

        const m = state.payloadMeta || {};
        const items = [];
        if (m.version !== undefined && m.version !== null && m.version !== '') {
            items.push('<div class="kv-item"><div class="kv-label">Verzija</div><div class="kv-val mono">' + esc('v' + m.version) + '</div></div>');
        }
        if (m.release_id) {
            items.push('<div class="kv-item"><div class="kv-label">Release ID</div><div class="kv-val mono" style="word-break:break-all;">' + esc(m.release_id) + '</div></div>');
        }
        if (m.size !== undefined && m.size !== null) {
            items.push('<div class="kv-item"><div class="kv-label">Veličina</div><div class="kv-val tabular-nums">' + esc(fmtBytes(m.size)) + '</div></div>');
        }
        if (m.created_at || m.built_at || m.timestamp) {
            items.push('<div class="kv-item"><div class="kv-label">Datum izdanja</div><div class="kv-val mono">' + esc(fmtDateTime(m.created_at || m.built_at || m.timestamp)) + '</div></div>');
        }
        if (m.signature || m.signed_at) {
            const sigText = m.signature ? 'Potpisano (' + String(m.signature).slice(0, 18) + '...)' : fmtDateTime(m.signed_at);
            items.push('<div class="kv-item"><div class="kv-label">Potpis</div><div class="kv-val mono">' + esc(sigText) + '</div></div>');
        }
        if (m.sha256) {
            items.push('<div class="kv-item" style="grid-column:1 / -1;"><div class="kv-label">SHA-256</div><div class="kv-val mono" style="display:flex; align-items:center; justify-content:space-between; gap:8px; word-break:break-all;"><span>' + esc(m.sha256) + '</span><button type="button" class="btn btn-ghost btn-sm" id="wis-payload-copy-sha">' + icon('copy', 14) + '<span>Kopiraj</span></button></div></div>');
        }

        const hasDownload = Boolean(m.version || m.release_id);
        card.innerHTML =
            '<div class="panel-header" style="flex-wrap:wrap; gap:8px;">' +
                '<div class="panel-title">' + icon('shield', 16) + '<span>Aktivna WIS Payload Verzija</span> <span class="badge badge-success">Verifikovano</span></div>' +
                '<div style="display:flex; gap:8px;">' +
                    '<button type="button" class="btn btn-secondary btn-sm" id="wis-payload-refresh-btn">' + icon('refresh', 14) + '<span>Osveži</span></button>' +
                    (hasDownload ? '<a class="btn btn-secondary btn-sm" href="/api/payload/download" download>' + icon('download', 14) + '<span>Preuzmi ZIP</span></a>' : '') +
                '</div>' +
            '</div>' +
            '<div class="panel-body">' +
                (items.length > 0 ? '<div class="kv-grid">' + items.join('') + '</div>' : '<div class="text-muted">Nema dodatnih metapodataka za aktivni payload.</div>') +
            '</div>';

        const rfBtn = document.getElementById('wis-payload-refresh-btn');
        if (rfBtn) rfBtn.addEventListener('click', loadPayloadVersion);
        const cpBtn = document.getElementById('wis-payload-copy-sha');
        if (cpBtn && m.sha256) {
            cpBtn.addEventListener('click', function () {
                copyText(m.sha256, 'Payload SHA-256');
            });
        }
    }

    function isDeviceSafe(dev) {
        if (!dev) return false;
        if (dev.is_safe === false) return false;
        if (dev.is_system === true || dev.locked === true || dev.is_zfs === true) return false;
        return Boolean(dev.is_safe);
    }

    function renderUsbBuilderCard() {
        const card = document.getElementById('wis-usb-builder-card');
        if (!card) return;

        let disksHtml = '';
        if (state.usbDevices.length === 0) {
            disksHtml = '<div class="empty-state">' + icon('usb', 24) + '<div>Nema pronađenih USB diskova u sistemu.</div></div>';
        } else {
            disksHtml = '<div class="card-grid">' + state.usbDevices.map(function (dev) {
                const safe = isDeviceSafe(dev);
                const devPath = dev.device_path || '';
                const isSelected = safe && state.selectedDevicePath === devPath;
                const sizeText = dev.size_formatted || (dev.size_bytes ? fmtBytes(dev.size_bytes) : '-');
                const blockedReason = dev.blocked_reason || 'Sistemski ili zaštićen disk';

                if (safe) {
                    return '<div class="panel" data-usb-card="' + esc(devPath) + '" role="button" tabindex="0" aria-pressed="' + (isSelected ? 'true' : 'false') + '" ' +
                        'style="cursor:pointer; border-width:2px; border-color:' + (isSelected ? 'var(--accent)' : 'var(--border)') + '; background:' + (isSelected ? 'var(--bg-surface-2)' : 'var(--bg-surface)') + ';">' +
                        '<div class="panel-body" style="display:flex; flex-direction:column; gap:6px;">' +
                            '<div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">' +
                                '<strong class="text-primary" style="display:flex; align-items:center; gap:6px;">' + icon('usb', 15) + '<span>' + esc(dev.model || 'USB Medij') + '</span></strong>' +
                                (isSelected
                                    ? '<span class="badge badge-accent">' + icon('check', 12) + ' Izabran</span>'
                                    : '<span class="badge badge-success">Bezbedan</span>') +
                            '</div>' +
                            '<div class="mono text-secondary" style="font-size:0.82rem;">' + esc(devPath) + '</div>' +
                            '<div style="display:flex; justify-content:space-between; font-size:0.8rem;" class="text-muted">' +
                                '<span>Kapacitet: <strong class="text-primary tabular-nums">' + esc(sizeText) + '</strong></span>' +
                                '<span class="mono">' + esc(String(dev.transport || 'usb').toUpperCase()) + '</span>' +
                            '</div>' +
                        '</div>' +
                    '</div>';
                }

                return '<div class="panel" style="cursor:not-allowed; opacity:0.85; border-width:1px; border-color:var(--danger); background:var(--bg-surface-2);">' +
                    '<div class="panel-body" style="display:flex; flex-direction:column; gap:6px;">' +
                        '<div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">' +
                            '<strong class="text-danger" style="display:flex; align-items:center; gap:6px;">' + icon('lock', 15) + '<span>' + esc(dev.model || 'Zaštićeni disk') + '</span></strong>' +
                            '<span class="badge badge-danger">ZASTICENO / SISTEMSKI</span>' +
                        '</div>' +
                        '<div class="mono text-muted" style="font-size:0.82rem;">' + esc(devPath) + '</div>' +
                        '<div class="text-danger" style="font-size:0.78rem;">' + esc(blockedReason) + ' (' + esc(sizeText) + ')</div>' +
                    '</div>' +
                '</div>';
            }).join('') + '</div>';
        }

        const prog = state.burnProgress;
        let progHtml = '';
        if (prog) {
            const pct = Math.max(0, Math.min(100, Number(prog.percent || 0)));
            const phase = String(prog.phase || 'idle');
            const phaseLabel = phase === 'completed' ? 'Završeno' : (phase === 'error' ? 'Greška' : phase.toUpperCase());
            const badgeCls = phase === 'completed' ? 'badge-success' : (phase === 'error' ? 'badge-danger' : 'badge-accent');
            const fillCls = phase === 'completed' ? 'is-success' : (phase === 'error' ? 'is-danger' : '');
            progHtml =
                '<div class="panel" style="background:var(--bg-surface-2);">' +
                    '<div class="panel-body" style="display:flex; flex-direction:column; gap:8px;">' +
                        '<div style="display:flex; justify-content:space-between; align-items:center;">' +
                            '<span class="badge ' + badgeCls + ' mono" id="wis-burn-phase-badge">' + esc(phaseLabel) + '</span>' +
                            '<span class="mono" id="wis-burn-pct-label">' + esc(pct) + '%</span>' +
                        '</div>' +
                        '<div class="progress-track"><div id="wis-burn-progress-fill" class="progress-fill ' + fillCls + '" style="width:' + esc(pct) + '%;"></div></div>' +
                        '<div class="mono text-secondary" id="wis-burn-log-line" style="font-size:0.8rem;">' + esc(prog.message || '') + '</div>' +
                    '</div>' +
                '</div>';
        }

        const canBurn = Boolean(state.selectedDevicePath && state.confirmWipe && !state.isBurning);

        card.innerHTML =
            '<div class="panel-header" style="flex-wrap:wrap; gap:8px;">' +
                '<div class="panel-title">' + icon('usb', 16) + '<span>UEFI USB Builder</span></div>' +
                '<button type="button" class="btn btn-secondary btn-sm" id="wis-usb-refresh-btn"' + (state.isBurning ? ' disabled' : '') + '>' + icon('refresh', 14) + '<span>Osveži diskove</span></button>' +
            '</div>' +
            '<div class="panel-body" style="display:flex; flex-direction:column; gap:14px;">' +
                '<div class="callout callout-warning">' +
                    icon('alert', 16) +
                    '<span>Kreiranje butabilnog USB medija nepovratno briše sve podatke na izabranom prenosivom disku. Sistemski i ZFS diskovi su hardverski zaključani.</span>' +
                '</div>' +
                disksHtml +
                '<div style="display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px;">' +
                    '<label class="checkbox-row" for="wis-usb-confirm-wipe">' +
                        '<input type="checkbox" id="wis-usb-confirm-wipe"' + (state.confirmWipe ? ' checked' : '') + (state.isBurning ? ' disabled' : '') + '>' +
                        '<span>Potvrđujem brisanje svih podataka na disku <strong class="mono">' + esc(state.selectedDevicePath || '...') + '</strong></span>' +
                    '</label>' +
                    '<button type="button" class="btn btn-danger-solid" id="wis-usb-burn-btn"' + (canBurn ? '' : ' disabled') + '>' +
                        icon('media', 15) +
                        '<span>Kreiraj Butabilni USB</span>' +
                    '</button>' +
                '</div>' +
                progHtml +
            '</div>';

        const rfBtn = document.getElementById('wis-usb-refresh-btn');
        if (rfBtn) rfBtn.addEventListener('click', loadUsbList);

        card.querySelectorAll('[data-usb-card]').forEach(function (el) {
            function selectDisk() {
                if (state.isBurning) return;
                const p = el.getAttribute('data-usb-card') || '';
                state.selectedDevicePath = (state.selectedDevicePath === p) ? '' : p;
                renderUsbBuilderCard();
            }
            el.addEventListener('click', selectDisk);
            el.addEventListener('keydown', function (ev) {
                if (ev.key === 'Enter' || ev.key === ' ') {
                    ev.preventDefault();
                    selectDisk();
                }
            });
        });

        const chk = document.getElementById('wis-usb-confirm-wipe');
        if (chk) {
            chk.addEventListener('change', function () {
                state.confirmWipe = Boolean(chk.checked);
                const burnBtn = document.getElementById('wis-usb-burn-btn');
                if (burnBtn) burnBtn.disabled = !(state.selectedDevicePath && state.confirmWipe && !state.isBurning);
            });
        }

        const burnBtn = document.getElementById('wis-usb-burn-btn');
        if (burnBtn) burnBtn.addEventListener('click', startBurn);
    }

    async function loadIsoInfo() {
        try {
            const res = await WIS.api('/api/wis/iso/info');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            state.isoInfo = await res.json();
        } catch (err) {
            state.isoInfo = { available: false, filename: 'Greška: ' + err.message };
        }
        renderIsoCard();
    }

    async function loadPayloadVersion() {
        state.payloadError = '';
        try {
            const res = await WIS.api('/api/payload/version');
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) {
                state.payloadMeta = null;
                state.payloadError = data.error || ('Nema validnog payload izdanja (HTTP ' + res.status + ').');
            } else {
                state.payloadMeta = data;
            }
        } catch (err) {
            state.payloadMeta = null;
            state.payloadError = 'Greška pri očitavanju payload verzije: ' + err.message;
        }
        renderPayloadCard();
    }

    async function loadUsbList() {
        try {
            const res = await WIS.api('/api/wis/usb/list');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            state.usbDevices = Array.isArray(data.devices) ? data.devices : [];
            if (state.selectedDevicePath) {
                const stillSafe = state.usbDevices.some(function (d) {
                    return d.device_path === state.selectedDevicePath && isDeviceSafe(d);
                });
                if (!stillSafe) {
                    state.selectedDevicePath = '';
                    state.confirmWipe = false;
                }
            }
        } catch (err) {
            state.usbDevices = [];
            showToast('Greška pri očitavanju USB diskova: ' + err.message, 'error');
        }
        renderUsbBuilderCard();
    }

    function closeBurnStream() {
        if (state.burnSource) {
            try { state.burnSource.close(); } catch (e) {}
            state.burnSource = null;
        }
    }

    function connectBurnStream() {
        closeBurnStream();
        const es = new EventSource('/api/wis/usb/progress');
        state.burnSource = es;
        es.onmessage = function (ev) {
            let data = null;
            try {
                data = JSON.parse(ev.data);
            } catch (e) {
                return;
            }
            state.burnProgress = data;
            renderUsbBuilderCard();
            if (data.phase === 'completed') {
                closeBurnStream();
                state.isBurning = false;
                state.confirmWipe = false;
                showToast('Butabilni USB medij je uspešno kreiran.', 'success');
                loadUsbList();
            } else if (data.phase === 'error') {
                closeBurnStream();
                state.isBurning = false;
                showToast('Greška pri narezivanju USB-a: ' + (data.message || ''), 'error');
                renderUsbBuilderCard();
            }
        };
        es.onerror = function () {
            if (state.burnProgress && state.burnProgress.phase !== 'completed' && state.burnProgress.phase !== 'error') {
                state.burnProgress = Object.assign({}, state.burnProgress, {
                    message: 'Veza sa streamom napretka je prekinuta.'
                });
                renderUsbBuilderCard();
            }
            closeBurnStream();
            state.isBurning = false;
        };
    }

    async function startBurn() {
        const devPath = state.selectedDevicePath;
        if (!devPath || !state.confirmWipe || state.isBurning) return;

        const confirmed = await WIS.confirmAction({
            title: 'Potvrda brisanja i narezivanja USB-a',
            message: 'Pokrećete formatiranje i upis WIS ISO slike na ' + devPath + '. Svi podaci sa ovog diska biće nepovratno obrisani. Nastaviti?',
            confirmLabel: 'Obriši i nareži',
            cancelLabel: 'Otkaži',
            variant: 'danger'
        });
        if (!confirmed) return;

        state.isBurning = true;
        state.burnProgress = {
            phase: 'starting',
            percent: 0,
            message: 'Slanje zahteva za kreiranje butabilnog USB-a na ' + devPath + '...'
        };
        renderUsbBuilderCard();

        try {
            const res = await WIS.adminFetch('/api/wis/usb/burn', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    device_path: devPath,
                    confirm_wipe: true
                })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            connectBurnStream();
        } catch (err) {
            state.isBurning = false;
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                state.burnProgress = { phase: 'error', percent: 0, message: 'Operacija otkazana (nedostaje admin token).' };
            } else {
                state.burnProgress = { phase: 'error', percent: 0, message: 'Greška pri pokretanju: ' + err.message };
                showToast('Greška pri pokretanju USB buildera: ' + err.message, 'error');
            }
            renderUsbBuilderCard();
        }
    }

    function load() {
        if (!state.initialized) {
            init();
        }
        return Promise.all([loadIsoInfo(), loadPayloadVersion(), loadUsbList()]);
    }

    function init() {
        if (state.initialized) {
            return;
        }
        state.initialized = true;
        renderIsoCard();
        renderPayloadCard();
        renderUsbBuilderCard();
    }

    window.WisMediaUI = {
        init: init,
        load: load
    };
})(window, document);
