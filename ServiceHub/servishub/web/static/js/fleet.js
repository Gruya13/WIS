/* ============================================================================
 * WIS Service — Ekran 1: Radionička Flota (js/fleet.js)
 * KPI kartice, filter čipovi, pretraga, Tabela/Grid preklopnik i Bulk akcije.
 * 0 emoji karaktera, 0 native dijaloga, strogo bez mock telemetrije.
 * ============================================================================ */

(function (window, document) {
    'use strict';

    const VIEW_STORAGE_KEY = 'wis_fleet_view';

    const PHASE_NAMES = {
        1: 'WinPE',
        2: 'DISM',
        3: 'OOBE',
        4: 'Drajveri',
        5: 'Zakrpe',
        6: 'Predaja'
    };

    const BULK_COMMANDS = [
        { action: 'retry_phase', label: 'Ponovi trenutnu fazu' },
        { action: 'jump_to_phase', label: 'Skoči na fazu (2–6)', paramType: 'phase' },
        { action: 'skip_step', label: 'Preskoči korak (step_id)', paramType: 'step_id' },
        { action: 'unlock_driver_gate', label: 'Otključaj driver gate', paramType: 'reason' },
        { action: 're_resolve_drivers', label: 'Ponovo reši drajvere' },
        { action: 'apply_payload_update', label: 'Primeni payload ažuriranje', paramType: 'mode' },
        { action: 'reboot_and_resume', label: 'Restart i nastavak' },
        { action: 'reboot_uefi', label: 'Restart u UEFI / BIOS' },
        { action: 'reboot_pxe', label: 'Restart u PXE mrežu' },
        { action: 'cancel', label: 'Otkaži instalaciju (Cancel)', danger: true },
        { action: 'abort', label: 'Prinudni prekid (Abort)', danger: true }
    ];

    const FILTER_DEFS = [
        { id: 'all', label: 'Sve' },
        { id: 'active', label: 'Aktivne' },
        { id: 'done', label: 'Završene' },
        { id: 'attention', label: 'Upozorenja' },
        { id: 'agy', label: 'AGY' }
    ];

    let initialized = false;
    let loading = false;
    let bulkAction = 'retry_phase';
    let bulkPhase = '2';
    let bulkStepId = '';
    let bulkMode = 'scripts_only';
    let bulkReason = '';
    let bulkBusy = false;
    let lastMobileState = null;

    function getWIS() {
        return window.WIS;
    }

    function safeEntries(devicesMap) {
        const src = devicesMap || (getWIS().state.devices || {});
        return Object.keys(src).map(function (key) {
            return { key: key, dev: src[key] || {} };
        });
    }

    function getDeviceTitle(key, d) {
        const hw = d.hw || {};
        const modelStr = ((hw.manufacturer || '') + ' ' + (hw.model || '')).trim();
        return modelStr || d.computer_name || key;
    }

    function getDeviceSerial(d) {
        const hw = d.hw || {};
        return d.serial_number || hw.serial || hw.serial_number || '';
    }

    function isAgyDevice(d) {
        const label = String(d.status_label || '');
        const status = String(d.status || '');
        return label.includes('AGY') || status.includes('AGY') || Boolean(d.agy_status || d.latest_agy_session);
    }

    function isAutopilotFlagged(d) {
        const ap = d.autopilot || {};
        const apStatus = ap.status || (d.hw && d.hw.autopilot_status) || '';
        const apVerdict = String(ap.binary_verdict || '').toUpperCase();
        return ap.is_locked === true || apVerdict === 'IMA_AUTOPILOT' || apStatus === 'Autopilot';
    }

    function isSmartFlagged(d) {
        const smart = d.smart || (d.tab_data && d.tab_data.smart) || null;
        if (!smart) return false;
        const cat = String(smart.Category || smart.category || '').toUpperCase();
        return cat === 'WARNING' || cat === 'CRITICAL';
    }

    function isAttentionDevice(d) {
        const label = String(d.status_label || '').toUpperCase();
        const diag = String(d.diagnostics_status || '').toUpperCase();
        const completed = getWIS().deviceIsCompleted(d);
        if (d.has_errors === true) return true;
        if (diag === 'THERMAL_CRITICAL') return true;
        if (label.includes('KVAR') || label.includes('UPOZORENJE') || label.includes('NEEDS_ATTENTION')) return true;
        if (d.is_paused) return true;
        if (isAutopilotFlagged(d)) return true;
        if (isSmartFlagged(d)) return true;
        if (completed && d.cooling_verified === false) return true;
        return false;
    }

    function isStaleDevice(d) {
        return Boolean(d.session_id && Number(d.last_seen_sec_ago) > 30);
    }

    function matchesFilter(d, filterId) {
        const completed = getWIS().deviceIsCompleted(d);
        switch (filterId) {
            case 'active':
                return !completed && !String(d.status_label || '').includes('Kvar (AGY)');
            case 'done':
                return completed;
            case 'attention':
                return isAttentionDevice(d);
            case 'agy':
                return isAgyDevice(d);
            case 'all':
            default:
                return true;
        }
    }

    function matchesQuery(key, d, rawQuery) {
        const q = String(rawQuery || '').trim().toLowerCase();
        if (!q) return true;
        const hw = d.hw || {};
        const haystack = [
            key,
            d.computer_name || '',
            d.device_id || '',
            d.device_tag || '',
            hw.manufacturer || '',
            hw.model || '',
            getDeviceSerial(d),
            d.client_ip || '',
            d.status_label || '',
            d.live_status || ''
        ].join(' ').toLowerCase();
        return haystack.includes(q);
    }

    function computeCounts(entries) {
        const counts = { all: entries.length, active: 0, done: 0, attention: 0, agy: 0 };
        for (let i = 0; i < entries.length; i++) {
            const d = entries[i].dev;
            if (matchesFilter(d, 'active')) counts.active++;
            if (matchesFilter(d, 'done')) counts.done++;
            if (matchesFilter(d, 'attention')) counts.attention++;
            if (matchesFilter(d, 'agy')) counts.agy++;
        }
        return counts;
    }

    function getFilteredEntries(entries) {
        const WIS = getWIS();
        const filterId = WIS.state.fleetFilter || 'all';
        const query = WIS.state.fleetQuery || '';
        const list = entries.filter(function (item) {
            return matchesFilter(item.dev, filterId) && matchesQuery(item.key, item.dev, query);
        });
        list.sort(function (a, b) {
            const attA = isAttentionDevice(a.dev) ? 0 : 1;
            const attB = isAttentionDevice(b.dev) ? 0 : 1;
            if (attA !== attB) return attA - attB;
            const doneA = WIS.deviceIsCompleted(a.dev) ? 1 : 0;
            const doneB = WIS.deviceIsCompleted(b.dev) ? 1 : 0;
            if (doneA !== doneB) return doneA - doneB;
            const seenA = Number(a.dev.last_seen || 0);
            const seenB = Number(b.dev.last_seen || 0);
            if (seenA !== seenB) return seenB - seenA;
            return a.key.localeCompare(b.key);
        });
        return list;
    }

    function getSavedView() {
        try {
            const v = localStorage.getItem(VIEW_STORAGE_KEY);
            if (v === 'grid' || v === 'table') return v;
        } catch (e) {}
        return 'table';
    }

    function getEffectiveView() {
        if (window.innerWidth < 768) return 'grid';
        return getWIS().state.fleetView || getSavedView();
    }

    function getStatusPillHtml(d) {
        const WIS = getWIS();
        const label = d.status_label || (WIS.deviceIsCompleted(d) ? 'Završeno' : 'Aktivno');
        const upper = String(label).toUpperCase();
        let cls = 'badge-accent';
        let iconName = 'activity';
        if (upper.includes('KVAR') || upper.includes('FAIL') || upper.includes('BLOCKED') || d.diagnostics_status === 'THERMAL_CRITICAL') {
            cls = 'badge-danger';
            iconName = 'xCircle';
        } else if (upper.includes('UPOZORENJE') || upper.includes('NEEDS_ATTENTION') || d.is_paused) {
            cls = 'badge-warning';
            iconName = 'alert';
        } else if (upper.includes('RESTART')) {
            cls = 'badge-violet';
            iconName = 'refresh';
        } else if (WIS.deviceIsCompleted(d)) {
            cls = 'badge-success';
            iconName = 'checkCircle';
        } else if (d.is_online === false) {
            cls = 'badge-neutral';
            iconName = 'clock';
        }
        return '<span class="badge ' + cls + '">' + WIS.icon(iconName, 12) + WIS.escapeHtml(label) + '</span>';
    }

    function buildDeviceBadges(d) {
        const WIS = getWIS();
        const parts = [];
        parts.push(WIS.getAutopilotBadge(d));
        const smartHtml = WIS.getSmartBadge(d);
        if (smartHtml) parts.push(smartHtml);
        const warrHtml = WIS.getWarrantyBadge(d);
        if (warrHtml) parts.push(warrHtml);

        if (d.is_paused) {
            parts.push('<span class="badge badge-warning">' + WIS.icon('alert', 12) + 'Pauzirano</span>');
        }
        if (d.usb_free) {
            parts.push('<span class="badge badge-success">' + WIS.icon('usb', 12) + 'USB slobodan</span>');
        }
        if (isStaleDevice(d)) {
            parts.push('<span class="badge badge-danger">' + WIS.icon('clock', 12) + 'STALE</span>');
        }
        return parts.join(' ');
    }

    function getProgressMeta(d) {
        const WIS = getWIS();
        const completed = WIS.deviceIsCompleted(d);
        const phase = Math.max(1, Math.min(6, Number(d.phase) || 1));
        const progRaw = d.worker_progress !== undefined && d.worker_progress !== null
            ? Number(d.worker_progress)
            : (completed ? 100 : Math.round(((phase - 1) / 5) * 100));
        const prog = Number.isFinite(progRaw) ? Math.max(0, Math.min(100, Math.round(progRaw))) : 0;
        const label = String(d.status_label || '').toUpperCase();
        const isError = label.includes('KVAR') || d.diagnostics_status === 'THERMAL_CRITICAL';
        const isWarn = !isError && (isAttentionDevice(d) || (completed && d.cooling_verified === false));
        return {
            phase: phase,
            prog: prog,
            completed: completed,
            error: isError,
            warning: isWarn,
            phaseName: PHASE_NAMES[phase] || ('Faza ' + phase)
        };
    }

    function renderKpis(counts) {
        const WIS = getWIS();
        const el = document.getElementById('fleet-kpis');
        if (!el) return;

        const cards = [
            {
                label: 'Ukupno uređaja',
                value: counts.all,
                sub: 'Registrovano u trenutnoj floti',
                iconName: 'fleet',
                colorClass: 'text-accent'
            },
            {
                label: 'Aktivno u radu',
                value: counts.active,
                sub: 'Instalacija ili dijagnostika u toku',
                iconName: 'activity',
                colorClass: 'text-primary'
            },
            {
                label: 'Završeno',
                value: counts.done,
                sub: 'Spremno za predaju ili servisirano',
                iconName: 'checkCircle',
                colorClass: 'text-success'
            },
            {
                label: 'Upozorenja / AP / SMART',
                value: counts.attention,
                sub: counts.agy + ' AGY intervencija u floti',
                iconName: 'alert',
                colorClass: counts.attention > 0 ? 'text-warning' : 'text-muted'
            }
        ];

        el.innerHTML = cards.map(function (c) {
            return '<div class="kpi-card">' +
                '<div class="kpi-top">' +
                    '<span class="kpi-label">' + WIS.escapeHtml(c.label) + '</span>' +
                    '<span class="kpi-icon ' + c.colorClass + '">' + WIS.icon(c.iconName, 16) + '</span>' +
                '</div>' +
                '<div class="kpi-value tabular-nums">' + c.value + '</div>' +
                '<div class="kpi-sub">' + WIS.escapeHtml(c.sub) + '</div>' +
            '</div>';
        }).join('');
    }

    function renderFilterChips(counts) {
        const WIS = getWIS();
        const container = document.getElementById('fleet-filters');
        if (!container) return;
        const activeFilter = WIS.state.fleetFilter || 'all';

        container.innerHTML = FILTER_DEFS.map(function (f) {
            const isActive = f.id === activeFilter;
            const cnt = counts[f.id] || 0;
            return '<button type="button" class="chip' + (isActive ? ' active' : '') + '" data-fleet-filter="' + f.id + '">' +
                '<span>' + WIS.escapeHtml(f.label) + '</span>' +
                '<span class="chip-count tabular-nums">' + cnt + '</span>' +
            '</button>';
        }).join('');
    }

    function syncViewToggleUI() {
        const toggle = document.getElementById('fleet-view-toggle');
        if (!toggle) return;
        const eff = getEffectiveView();
        const btns = toggle.querySelectorAll('[data-view]');
        for (let i = 0; i < btns.length; i++) {
            const active = btns[i].getAttribute('data-view') === eff;
            btns[i].classList.toggle('active', active);
            btns[i].setAttribute('aria-pressed', active ? 'true' : 'false');
        }
    }

    function syncSelectAllCheckbox(filtered) {
        const box = document.getElementById('fleet-select-all');
        if (!box) return;
        const selected = getWIS().state.selectedDeviceIds;
        if (filtered.length === 0) {
            box.checked = false;
            box.indeterminate = false;
            return;
        }
        let hit = 0;
        for (let i = 0; i < filtered.length; i++) {
            if (selected.has(filtered[i].key)) hit++;
        }
        box.checked = hit === filtered.length;
        box.indeterminate = hit > 0 && hit < filtered.length;
    }

    function renderBulkBar() {
        const WIS = getWIS();
        const bar = document.getElementById('fleet-bulk-bar');
        if (!bar) return;

        const canCmd = !(WIS.state && WIS.state.currentUser && typeof WIS.hasPermission === 'function' && !WIS.hasPermission('commands'));
        const count = WIS.state.selectedDeviceIds.size;
        if (!canCmd || count === 0) {
            bar.classList.add('hidden');
            bar.innerHTML = '';
            return;
        }

        const cmdDef = BULK_COMMANDS.find(function (c) { return c.action === bulkAction; }) || BULK_COMMANDS[0];
        let paramHtml = '';
        if (cmdDef.paramType === 'phase') {
            paramHtml = '<select id="fleet-bulk-phase" class="select" aria-label="Ciljna faza" style="width:auto; min-width:130px;">' +
                [2, 3, 4, 5, 6].map(function (p) {
                    return '<option value="' + p + '"' + (String(p) === String(bulkPhase) ? ' selected' : '') + '>Faza ' + p + ': ' + WIS.escapeHtml(PHASE_NAMES[p]) + '</option>';
                }).join('') +
            '</select>';
        } else if (cmdDef.paramType === 'step_id') {
            paramHtml = '<input type="text" id="fleet-bulk-step-id" class="input mono" placeholder="step_id (opciono)" value="' + WIS.escapeHtml(bulkStepId) + '" style="width:170px;">';
        } else if (cmdDef.paramType === 'mode') {
            paramHtml = '<select id="fleet-bulk-mode" class="select" aria-label="Režim ažuriranja" style="width:auto; min-width:155px;">' +
                '<option value="scripts_only"' + (bulkMode === 'scripts_only' ? ' selected' : '') + '>scripts_only</option>' +
                '<option value="full_restart"' + (bulkMode === 'full_restart' ? ' selected' : '') + '>full_restart</option>' +
            '</select>';
        } else if (cmdDef.paramType === 'reason') {
            paramHtml = '<input type="text" id="fleet-bulk-reason" class="input" placeholder="Razlog (opciono)" value="' + WIS.escapeHtml(bulkReason) + '" style="width:190px;">';
        }

        const optionsHtml = BULK_COMMANDS.map(function (c) {
            return '<option value="' + c.action + '"' + (c.action === bulkAction ? ' selected' : '') + '>' +
                WIS.escapeHtml(c.label) + '</option>';
        }).join('');

        bar.classList.remove('hidden');
        bar.innerHTML =
            '<div class="bulk-bar-info">' +
                WIS.icon('checkCircle', 15) +
                '<span>Izabrano: <strong class="tabular-nums">' + count + '</strong></span>' +
            '</div>' +
            '<div class="toolbar-group" style="flex:1; justify-content:flex-end; flex-wrap:wrap;">' +
                '<select id="fleet-bulk-action" class="select" aria-label="Masovna komanda" style="width:auto; min-width:210px;">' +
                    optionsHtml +
                '</select>' +
                paramHtml +
                '<button type="button" id="fleet-bulk-send-btn" class="btn ' + (cmdDef.danger ? 'btn-danger-solid' : 'btn-primary') + ' btn-sm"' + (bulkBusy ? ' disabled' : '') + '>' +
                    WIS.icon(cmdDef.danger ? 'alert' : 'play', 14) +
                    '<span>' + (bulkBusy ? 'Slanje...' : 'Pošalji na izabrane') + '</span>' +
                '</button>' +
                '<button type="button" id="fleet-bulk-clear-btn" class="btn btn-secondary btn-sm">' +
                    WIS.icon('close', 14) +
                    '<span>Poništi izbor</span>' +
                '</button>' +
            '</div>';

        const actionSel = document.getElementById('fleet-bulk-action');
        if (actionSel) {
            actionSel.addEventListener('change', function () {
                bulkAction = actionSel.value;
                renderBulkBar();
            });
        }
        const phaseSel = document.getElementById('fleet-bulk-phase');
        if (phaseSel) {
            phaseSel.addEventListener('change', function () { bulkPhase = phaseSel.value; });
        }
        const stepInp = document.getElementById('fleet-bulk-step-id');
        if (stepInp) {
            stepInp.addEventListener('input', function () { bulkStepId = stepInp.value; });
        }
        const modeSel = document.getElementById('fleet-bulk-mode');
        if (modeSel) {
            modeSel.addEventListener('change', function () { bulkMode = modeSel.value; });
        }
        const reasonInp = document.getElementById('fleet-bulk-reason');
        if (reasonInp) {
            reasonInp.addEventListener('input', function () { bulkReason = reasonInp.value; });
        }
        const clearBtn = document.getElementById('fleet-bulk-clear-btn');
        if (clearBtn) {
            clearBtn.addEventListener('click', clearSelection);
        }
        const sendBtn = document.getElementById('fleet-bulk-send-btn');
        if (sendBtn) {
            sendBtn.addEventListener('click', sendBulkCommand);
        }
    }

    async function sendBulkCommand() {
        const WIS = getWIS();
        const ids = Array.from(WIS.state.selectedDeviceIds);
        if (ids.length === 0 || bulkBusy) return;

        const cmdDef = BULK_COMMANDS.find(function (c) { return c.action === bulkAction; }) || BULK_COMMANDS[0];
        const params = {};
        if (cmdDef.paramType === 'phase') {
            params.phase = Math.max(2, Math.min(6, parseInt(bulkPhase, 10) || 2));
        } else if (cmdDef.paramType === 'step_id') {
            const st = bulkStepId.trim();
            if (st) params.step_id = st;
        } else if (cmdDef.paramType === 'mode') {
            params.mode = bulkMode === 'full_restart' ? 'full_restart' : 'scripts_only';
        } else if (cmdDef.paramType === 'reason') {
            const r = bulkReason.trim();
            if (r) params.reason = r;
        }

        const paramSummary = Object.keys(params).length > 0 ? ' (' + JSON.stringify(params) + ')' : '';
        const confirmed = await WIS.confirmAction({
            title: 'Masovna komanda: ' + cmdDef.label,
            message: 'Komanda "' + bulkAction + '"' + paramSummary + ' biće poslata na ' + ids.length + ' izabranih uređaja.',
            confirmLabel: cmdDef.danger ? 'Pošalji prekid' : 'Pošalji komandu',
            cancelLabel: 'Otkaži',
            variant: cmdDef.danger ? 'danger' : 'warning'
        });
        if (!confirmed) return;

        bulkBusy = true;
        renderBulkBar();
        try {
            const res = await WIS.adminFetch('/api/fleet/command', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    action: bulkAction,
                    params: params,
                    device_ids: ids
                })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) {
                throw new Error(data.error || ('HTTP ' + res.status));
            }
            const affected = data.count !== undefined ? data.count : (Array.isArray(data.matched_devices) ? data.matched_devices.length : 0);
            WIS.showToast('Komanda "' + bulkAction + '" prosleđena na ' + affected + ' uređaja.', affected > 0 ? 'success' : 'warning');
            if (affected > 0) {
                WIS.state.selectedDeviceIds.clear();
            }
            render();
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                WIS.showToast('Masovna komanda otkazana (Admin autorizacija).', 'warning');
            } else {
                WIS.showToast('Greška pri slanju masovne komande: ' + (err.message || err), 'error');
            }
        } finally {
            bulkBusy = false;
            renderBulkBar();
        }
    }

    function renderTable(filtered) {
        const WIS = getWIS();
        const selected = WIS.state.selectedDeviceIds;
        const rows = filtered.map(function (item) {
            const key = item.key;
            const d = item.dev;
            const title = getDeviceTitle(key, d);
            const host = d.computer_name || key;
            const serial = getDeviceSerial(d);
            const ip = d.client_ip || '';
            const pm = getProgressMeta(d);
            const isSel = selected.has(key);
            const duration = d.duration_formatted || (d.duration_seconds ? WIS.formatDuration(d.duration_seconds) : (pm.completed ? '-' : 'U toku'));
            const liveText = WIS.deviceLiveStatus(d);

            return '<tr class="fleet-row' + (isSel ? ' is-selected' : '') + '" data-dev-key="' + WIS.escapeHtml(key) + '" style="cursor:pointer;">' +
                '<td data-label="Izbor" style="width:42px;">' +
                    '<input type="checkbox" class="fleet-row-check" data-dev-key="' + WIS.escapeHtml(key) + '" aria-label="Izaberi ' + WIS.escapeHtml(host) + '"' + (isSel ? ' checked' : '') + '>' +
                '</td>' +
                '<td data-label="Uređaj">' +
                    '<div style="font-weight:600; color:var(--text-primary);">' + WIS.escapeHtml(title) + '</div>' +
                    '<div class="mono text-muted" style="font-size:0.75rem; margin-top:2px;">' +
                        WIS.escapeHtml(host) +
                        (serial ? ' · S/N: ' + WIS.escapeHtml(serial) : '') +
                        (ip ? ' · ' + WIS.escapeHtml(ip) : '') +
                    '</div>' +
                '</td>' +
                '<td data-label="Faza & Napredak" style="min-width:210px;">' +
                    '<div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:4px; font-size:0.76rem;">' +
                        '<span class="text-secondary">' + pm.phase + '/6 ' + WIS.escapeHtml(pm.phaseName) + '</span>' +
                        '<span class="mono tabular-nums" style="font-weight:600;">' + pm.prog + '%</span>' +
                    '</div>' +
                    WIS.renderPhaseStepper(pm.phase, { completed: pm.completed, warning: pm.warning, error: pm.error }) +
                    '<div class="truncate text-muted" style="font-size:0.72rem; margin-top:4px; max-width:260px;" title="' + WIS.escapeHtml(liveText) + '">' + WIS.escapeHtml(liveText) + '</div>' +
                '</td>' +
                '<td data-label="Status">' + getStatusPillHtml(d) + '</td>' +
                '<td data-label="Provere">' +
                    '<div style="display:flex; flex-wrap:wrap; gap:4px;">' + buildDeviceBadges(d) + '</div>' +
                '</td>' +
                '<td data-label="Trajanje" class="mono tabular-nums" style="white-space:nowrap;">' + WIS.escapeHtml(duration) + '</td>' +
            '</tr>';
        }).join('');

        return '<div class="table-wrap">' +
            '<table class="data-table">' +
                '<thead><tr>' +
                    '<th style="width:42px;"><span class="hidden">Izbor</span></th>' +
                    '<th>Uređaj</th>' +
                    '<th>Faza & Napredak</th>' +
                    '<th>Status</th>' +
                    '<th>Bezbednost & Hardver</th>' +
                    '<th>Trajanje</th>' +
                '</tr></thead>' +
                '<tbody>' + rows + '</tbody>' +
            '</table>' +
        '</div>';
    }

    function renderGrid(filtered) {
        const WIS = getWIS();
        const selected = WIS.state.selectedDeviceIds;
        const cards = filtered.map(function (item) {
            const key = item.key;
            const d = item.dev;
            const title = getDeviceTitle(key, d);
            const host = d.computer_name || key;
            const serial = getDeviceSerial(d);
            const ip = d.client_ip || '';
            const pm = getProgressMeta(d);
            const isSel = selected.has(key);
            const duration = d.duration_formatted || (d.duration_seconds ? WIS.formatDuration(d.duration_seconds) : (pm.completed ? '-' : 'U toku'));
            const liveText = WIS.deviceLiveStatus(d);
            const cls = [
                'device-card',
                isSel ? 'is-selected' : '',
                pm.error ? 'is-attention' : (pm.warning ? 'is-warning' : (pm.completed ? 'is-done' : ''))
            ].filter(Boolean).join(' ');

            return '<article class="' + cls + '" data-dev-key="' + WIS.escapeHtml(key) + '" style="cursor:pointer;">' +
                '<div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">' +
                    '<div style="display:flex; align-items:flex-start; gap:10px; min-width:0;">' +
                        '<input type="checkbox" class="fleet-row-check" data-dev-key="' + WIS.escapeHtml(key) + '" aria-label="Izaberi ' + WIS.escapeHtml(host) + '" style="margin-top:3px;"' + (isSel ? ' checked' : '') + '>' +
                        '<div style="min-width:0;">' +
                            '<div style="font-weight:600; color:var(--text-primary);" class="truncate">' + WIS.escapeHtml(title) + '</div>' +
                            '<div class="mono text-muted" style="font-size:0.74rem; margin-top:2px;">' +
                                WIS.escapeHtml(host) +
                                (serial ? ' · ' + WIS.escapeHtml(serial) : '') +
                            '</div>' +
                        '</div>' +
                    '</div>' +
                    getStatusPillHtml(d) +
                '</div>' +
                '<div style="margin-top:12px;">' +
                    '<div style="display:flex; justify-content:space-between; font-size:0.76rem; margin-bottom:4px;">' +
                        '<span class="text-secondary">Faza ' + pm.phase + '/6 · ' + WIS.escapeHtml(pm.phaseName) + '</span>' +
                        '<span class="mono tabular-nums" style="font-weight:600;">' + pm.prog + '%</span>' +
                    '</div>' +
                    WIS.renderPhaseStepper(pm.phase, { completed: pm.completed, warning: pm.warning, error: pm.error }) +
                    '<div class="truncate text-muted" style="font-size:0.74rem; margin-top:6px;" title="' + WIS.escapeHtml(liveText) + '">' + WIS.escapeHtml(liveText) + '</div>' +
                '</div>' +
                '<div style="display:flex; flex-wrap:wrap; gap:4px; margin-top:10px;">' + buildDeviceBadges(d) + '</div>' +
                '<div style="display:flex; justify-content:space-between; align-items:center; margin-top:10px; padding-top:8px; border-top:1px solid var(--border-subtle); font-size:0.75rem; color:var(--text-muted);">' +
                    '<span class="mono">' + WIS.escapeHtml(ip || 'Lokalno') + '</span>' +
                    '<span class="mono tabular-nums">' + WIS.icon('clock', 12) + ' ' + WIS.escapeHtml(duration) + '</span>' +
                '</div>' +
            '</article>';
        }).join('');

        return '<div class="card-grid">' + cards + '</div>';
    }

    function bindRenderedEvents(container) {
        if (!container) return;
        const checks = container.querySelectorAll('.fleet-row-check');
        for (let i = 0; i < checks.length; i++) {
            checks[i].addEventListener('click', function (ev) {
                ev.stopPropagation();
            });
            checks[i].addEventListener('change', function (ev) {
                ev.stopPropagation();
                const key = ev.target.getAttribute('data-dev-key');
                if (!key) return;
                const sel = getWIS().state.selectedDeviceIds;
                if (ev.target.checked) sel.add(key);
                else sel.delete(key);
                render();
            });
        }

        const targets = container.querySelectorAll('[data-dev-key].fleet-row, [data-dev-key].device-card');
        for (let j = 0; j < targets.length; j++) {
            targets[j].addEventListener('click', function (ev) {
                if (ev.target.closest('input, button, a, select')) return;
                const key = targets[j].getAttribute('data-dev-key');
                if (key && window.CockpitUI && typeof window.CockpitUI.open === 'function') {
                    window.CockpitUI.open(key, 'overview');
                }
            });
        }
    }

    function render(devicesMap) {
        const WIS = getWIS();
        if (devicesMap && typeof devicesMap === 'object') {
            WIS.state.devices = devicesMap;
        }
        const entries = safeEntries(WIS.state.devices);
        const presentKeys = new Set(entries.map(function (e) { return e.key; }));
        WIS.state.selectedDeviceIds.forEach(function (id) {
            if (!presentKeys.has(id)) WIS.state.selectedDeviceIds.delete(id);
        });

        const counts = computeCounts(entries);
        const filtered = getFilteredEntries(entries);

        renderKpis(counts);
        renderFilterChips(counts);
        syncViewToggleUI();
        const canCmd = !(WIS.state && WIS.state.currentUser && typeof WIS.hasPermission === 'function' && !WIS.hasPermission('commands'));
        const selectAllBox = document.getElementById('fleet-select-all');
        if (selectAllBox && selectAllBox.parentElement) {
            selectAllBox.parentElement.style.display = canCmd ? '' : 'none';
        }
        if (!canCmd) {
            WIS.state.selectedDeviceIds.clear();
        }
        syncSelectAllCheckbox(filtered);
        renderBulkBar();

        const container = document.getElementById('fleet-container');
        if (!container) return;

        if (entries.length === 0) {
            container.innerHTML =
                '<div class="empty-state">' +
                    WIS.icon('fleet', 36) +
                    '<h3>Nema aktivnih radnih stanica</h3>' +
                    '<p>Čim klijent pokrene WIS instalaciju ili pošalje telemetriju na LAN mreži, pojaviće se ovde.</p>' +
                '</div>';
            return;
        }

        if (filtered.length === 0) {
            container.innerHTML =
                '<div class="empty-state">' +
                    WIS.icon('search', 32) +
                    '<h3>Nema uređaja za zadate filtere</h3>' +
                    '<p>Promenite tekst pretrage ili izaberite drugi filter čip.</p>' +
                '</div>';
            return;
        }

        container.innerHTML = getEffectiveView() === 'grid' ? renderGrid(filtered) : renderTable(filtered);
        bindRenderedEvents(container);
    }

    async function load() {
        if (loading) return;
        loading = true;
        const WIS = getWIS();
        try {
            const res = await WIS.api('/api/devices');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            const map = (data && typeof data === 'object' && !Array.isArray(data)) ? data : {};
            WIS.state.devices = map;
            render(map);
            if (window.CockpitUI && window.CockpitUI.isOpen && window.CockpitUI.isOpen() && typeof window.CockpitUI.refreshLive === 'function') {
                window.CockpitUI.refreshLive();
            }
        } catch (err) {
            // Tihi retry na sledećem intervalu pollinga
        } finally {
            loading = false;
        }
    }

    function setFilter(filterId) {
        const next = FILTER_DEFS.some(function (f) { return f.id === filterId; }) ? filterId : 'all';
        getWIS().state.fleetFilter = next;
        render();
    }

    function setView(viewMode) {
        const next = viewMode === 'grid' ? 'grid' : 'table';
        getWIS().state.fleetView = next;
        try {
            localStorage.setItem(VIEW_STORAGE_KEY, next);
        } catch (e) {}
        render();
    }

    function clearSelection() {
        getWIS().state.selectedDeviceIds.clear();
        render();
    }

    function getDevices() {
        return getWIS().state.devices || {};
    }

    function init() {
        if (initialized) return;
        initialized = true;
        const WIS = getWIS();
        WIS.state.fleetView = getSavedView();
        lastMobileState = window.innerWidth < 768;

        const searchEl = document.getElementById('fleet-search-input');
        if (searchEl) {
            searchEl.addEventListener('input', function () {
                WIS.state.fleetQuery = searchEl.value;
                render();
            });
        }

        const filtersEl = document.getElementById('fleet-filters');
        if (filtersEl) {
            filtersEl.addEventListener('click', function (ev) {
                const btn = ev.target.closest('[data-fleet-filter]');
                if (!btn) return;
                setFilter(btn.getAttribute('data-fleet-filter'));
            });
        }

        const viewToggle = document.getElementById('fleet-view-toggle');
        if (viewToggle) {
            viewToggle.addEventListener('click', function (ev) {
                const btn = ev.target.closest('[data-view]');
                if (!btn) return;
                setView(btn.getAttribute('data-view'));
            });
        }

        const selectAll = document.getElementById('fleet-select-all');
        if (selectAll) {
            selectAll.addEventListener('change', function () {
                const filtered = getFilteredEntries(safeEntries(WIS.state.devices));
                if (selectAll.checked) {
                    for (let i = 0; i < filtered.length; i++) {
                        WIS.state.selectedDeviceIds.add(filtered[i].key);
                    }
                } else {
                    for (let j = 0; j < filtered.length; j++) {
                        WIS.state.selectedDeviceIds.delete(filtered[j].key);
                    }
                }
                render();
            });
        }

        window.addEventListener('resize', function () {
            const isMobile = window.innerWidth < 768;
            if (isMobile !== lastMobileState) {
                lastMobileState = isMobile;
                render();
            }
        });

        render();
    }

    window.FleetUI = {
        init: init,
        load: load,
        render: render,
        setFilter: setFilter,
        setView: setView,
        getDevices: getDevices,
        clearSelection: clearSelection
    };
    window.updateFleet = load;
})(window, document);
