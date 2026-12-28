/* ============================================================================
 * WIS Service — Ekran 2: Arhiva Servisnih Kartona (js/records.js)
 * Poziva GET /api/reports?q=&status=&limit=200, filter čipovi sa counts,
 * desktop tabela (td[data-label]) / mobilne kartice, direktna štampa i cockpit.
 * 0 emoji karaktera, 0 native dijaloga, strogo bez mock podataka.
 * ============================================================================ */

(function (window, document) {
    'use strict';

    const FILTER_DEFS = [
        { id: 'all', label: 'Sve' },
        { id: 'ready', label: 'Spremno za predaju' },
        { id: 'warning', label: 'Upozorenje' },
        { id: 'fail', label: 'Kvar' },
        { id: 'autopilot', label: 'Autopilot' },
        { id: 'agy', label: 'AGY' }
    ];

    let initialized = false;
    let activeStatus = 'all';
    let searchQuery = '';
    let searchTimer = null;
    let lastCounts = { all: 0, ready: 0, warning: 0, fail: 0, autopilot: 0, agy: 0 };
    let lastItems = [];

    function getWIS() {
        return window.WIS;
    }

    function renderFilters(counts) {
        const WIS = getWIS();
        const el = document.getElementById('records-filters');
        if (!el) return;
        const c = counts || lastCounts;
        el.innerHTML = FILTER_DEFS.map(function (f) {
            const active = f.id === activeStatus;
            const cnt = Number(c[f.id] || 0);
            return '<button type="button" class="chip' + (active ? ' active' : '') + '" data-rec-status="' + f.id + '">' +
                '<span>' + WIS.escapeHtml(f.label) + '</span>' +
                '<span class="chip-count tabular-nums">' + cnt + '</span>' +
            '</button>';
        }).join('');
    }

    function renderHwTestSummary(hwtest) {
        const WIS = getWIS();
        if (!hwtest || typeof hwtest !== 'object') {
            return '<span class="text-muted">N/A</span>';
        }
        const passCnt = Number(hwtest.pass || 0);
        const failCnt = Number(hwtest.fail || 0);
        const skipCnt = Number(hwtest.skip || 0);
        const overall = String(hwtest.overall || '').toUpperCase();
        const cls = overall === 'FAIL' || failCnt > 0 ? 'badge-danger'
            : (overall === 'PASS_WITH_SKIP' || skipCnt > 0 ? 'badge-warning' : 'badge-success');
        return '<span class="badge ' + cls + ' mono tabular-nums">' +
            passCnt + 'P / ' + failCnt + 'F / ' + skipCnt + 'S' +
        '</span>';
    }

    function buildRecordForCockpit(item) {
        return Object.assign({}, item, {
            hw: {
                manufacturer: item.manufacturer || '',
                model: item.model || '',
                serial: item.serial || ''
            },
            serial_number: item.serial || '',
            computer_name: item.computer_name || item.device_id
        });
    }

    function renderTable(items) {
        const WIS = getWIS();
        const container = document.getElementById('records-container');
        if (!container) return;

        if (!Array.isArray(items) || items.length === 0) {
            container.innerHTML =
                '<div class="empty-state">' +
                    WIS.icon('records', 36) +
                    '<h3>Nema pronađenih servisnih kartona</h3>' +
                    '<p>Promenite pretragu ili izaberite drugi filter statusa.</p>' +
                '</div>';
            return;
        }

        const rows = items.map(function (item, idx) {
            const devId = item.device_id || item.computer_name || '';
            const serial = item.serial || '';
            const model = ((item.manufacturer || '') + ' ' + (item.model || '')).trim() || 'N/A';
            const dateStr = item.timestamp_iso
                ? WIS.formatDateTime(item.timestamp_iso)
                : (item.timestamp ? WIS.formatDateTime(item.timestamp) : '-');
            const agyCnt = Number(item.agy_count || 0);
            const agyHtml = agyCnt > 0
                ? '<span class="badge badge-violet tabular-nums">' + agyCnt + '</span>'
                : '<span class="text-muted mono">0</span>';

            return '<tr>' +
                '<td data-label="Uređaj & S/N">' +
                    '<div style="font-weight:600; color:var(--text-primary);">' + WIS.escapeHtml(item.computer_name || devId) + '</div>' +
                    '<div class="mono text-muted" style="font-size:0.74rem;">' + WIS.escapeHtml(serial || 'S/N N/A') + '</div>' +
                '</td>' +
                '<td data-label="Model">' + WIS.escapeHtml(model) + '</td>' +
                '<td data-label="Datum" class="mono" style="white-space:nowrap; font-size:0.78rem;">' + WIS.escapeHtml(dateStr) + '</td>' +
                '<td data-label="Handover">' + WIS.getHandoverBadge(item) + '</td>' +
                '<td data-label="Autopilot">' + WIS.getAutopilotBadge(item) + '</td>' +
                '<td data-label="HWTest">' + renderHwTestSummary(item.hwtest_summary) + '</td>' +
                '<td data-label="AGY">' + agyHtml + '</td>' +
                '<td data-label="Akcije">' +
                    '<div style="display:flex; gap:6px; flex-wrap:wrap;">' +
                        '<button type="button" class="btn btn-secondary btn-sm" data-rec-act="report" data-rec-idx="' + idx + '">' +
                            WIS.icon('records', 13) + '<span>Karton</span>' +
                        '</button>' +
                        '<button type="button" class="btn btn-secondary btn-sm" data-rec-act="history" data-rec-idx="' + idx + '">' +
                            WIS.icon('history', 13) + '<span>Istorija</span>' +
                        '</button>' +
                        '<button type="button" class="btn btn-ghost btn-sm" data-rec-act="print" data-rec-idx="' + idx + '" title="Štampaj / PDF">' +
                            WIS.icon('print', 13) + '<span>Štampaj</span>' +
                        '</button>' +
                    '</div>' +
                '</td>' +
            '</tr>';
        }).join('');

        container.innerHTML =
            '<div class="table-wrap">' +
                '<table class="data-table">' +
                    '<thead><tr>' +
                        '<th>Uređaj & S/N</th>' +
                        '<th>Model</th>' +
                        '<th>Datum</th>' +
                        '<th>Status</th>' +
                        '<th>Autopilot</th>' +
                        '<th>HWTest</th>' +
                        '<th>AGY</th>' +
                        '<th>Akcije</th>' +
                    '</tr></thead>' +
                    '<tbody>' + rows + '</tbody>' +
                '</table>' +
            '</div>';

        const btns = container.querySelectorAll('[data-rec-act]');
        for (let i = 0; i < btns.length; i++) {
            btns[i].addEventListener('click', function () {
                const act = btns[i].getAttribute('data-rec-act');
                const idx = parseInt(btns[i].getAttribute('data-rec-idx'), 10);
                const item = lastItems[idx];
                if (!item) return;
                const devKey = item.device_id || item.computer_name || item.serial;
                if (act === 'print') {
                    if (window.CockpitUI && typeof window.CockpitUI.printCertificate === 'function') {
                        window.CockpitUI.printCertificate(devKey);
                    }
                    return;
                }
                if (window.CockpitUI && typeof window.CockpitUI.open === 'function') {
                    window.CockpitUI.open(devKey, act === 'history' ? 'history' : 'report', {
                        record: buildRecordForCockpit(item)
                    });
                }
            });
        }
    }

    async function load() {
        const WIS = getWIS();
        const container = document.getElementById('records-container');
        if (!container) return;

        renderFilters(lastCounts);
        container.innerHTML = '<div class="skeleton" style="height:180px;"></div>';

        const qs = new URLSearchParams();
        if (searchQuery.trim()) qs.set('q', searchQuery.trim());
        qs.set('status', activeStatus || 'all');
        qs.set('limit', '200');

        try {
            const res = await WIS.api('/api/reports?' + qs.toString());
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            lastCounts = Object.assign({ all: 0, ready: 0, warning: 0, fail: 0, autopilot: 0, agy: 0 }, data.counts || {});
            lastItems = Array.isArray(data.items) ? data.items : [];
            renderFilters(lastCounts);
            renderTable(lastItems);
        } catch (err) {
            container.innerHTML =
                '<div class="callout callout-danger">' +
                    WIS.icon('alert', 16) +
                    '<span>Greška pri učitavanju arhive servisnih kartona: ' + WIS.escapeHtml(err.message || err) + '</span>' +
                '</div>';
        }
    }

    function init() {
        if (initialized) return;
        initialized = true;

        renderFilters(lastCounts);

        const searchEl = document.getElementById('records-search-input');
        if (searchEl) {
            searchEl.addEventListener('input', function () {
                searchQuery = searchEl.value;
                if (searchTimer) window.clearTimeout(searchTimer);
                searchTimer = window.setTimeout(load, 220);
            });
        }

        const filtersEl = document.getElementById('records-filters');
        if (filtersEl) {
            filtersEl.addEventListener('click', function (ev) {
                const btn = ev.target.closest('[data-rec-status]');
                if (!btn) return;
                activeStatus = btn.getAttribute('data-rec-status') || 'all';
                load();
            });
        }

        const refreshBtn = document.getElementById('records-refresh-btn');
        if (refreshBtn) {
            refreshBtn.addEventListener('click', load);
        }
    }

    window.RecordsUI = {
        init: init,
        load: load
    };
})(window, document);
