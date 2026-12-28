(function (window, document) {
    'use strict';

    const WIS = window.WIS;
    if (!WIS) {
        return;
    }

    const esc = WIS.escapeHtml;
    const icon = WIS.icon;
    const fmtBytes = WIS.formatBytes;
    const fmtDuration = WIS.formatDuration;

    const PHASE_LABELS = {
        Phase1: 'Faza 1 (Mreža)',
        Phase2: 'Faza 2 (Drajveri)',
        Phase3: 'Faza 3 (Optimiz.)',
        Phase4: 'Faza 4 (Programi)',
        Phase5: 'Faza 5 (Stres)',
        Phase6: 'Faza 6 (Završetak)'
    };

    const STORAGE_LABELS = {
        updates_dir: 'Windows 11 Zakrpe',
        driver_pool_dir: 'Driver Pool',
        reports_dir: 'Servisni Kartoni',
        wis_dir: 'WIS ISO / Mediji'
    };

    const state = {
        initialized: false,
        benchmark: null,
        statusData: null
    };

    function renderDonutSvg(pctValue, colorVar, labelText) {
        const hasVal = pctValue !== null && pctValue !== undefined && Number.isFinite(Number(pctValue));
        const clamped = hasVal ? Math.max(0, Math.min(100, Number(pctValue))) : 0;
        const r = 44;
        const c = 2 * Math.PI * r;
        const dashOffset = c * (1 - clamped / 100);
        const centerText = hasVal ? clamped.toFixed(clamped % 1 === 0 ? 0 : 1) + '%' : 'N/A';

        return '<svg class="chart-svg" viewBox="0 0 120 120" width="120" height="120" role="img" aria-label="' + esc(labelText) + '">' +
            '<circle cx="60" cy="60" r="' + r + '" fill="none" stroke="var(--border)" stroke-width="11"/>' +
            (hasVal
                ? '<circle cx="60" cy="60" r="' + r + '" fill="none" stroke="' + colorVar + '" stroke-width="11" stroke-linecap="round" ' +
                  'stroke-dasharray="' + c.toFixed(2) + '" stroke-dashoffset="' + dashOffset.toFixed(2) + '" transform="rotate(-90 60 60)"/>'
                : '') +
            '<text x="60" y="58" text-anchor="middle" dominant-baseline="middle" fill="var(--text-primary)" font-size="20" font-weight="700">' + esc(centerText) + '</text>' +
            '<text x="60" y="76" text-anchor="middle" fill="var(--text-muted)" font-size="9.5">' + esc(labelText) + '</text>' +
        '</svg>';
    }

    function renderPhaseBarSvg(phaseAverages, bottleneckKey) {
        const keys = Object.keys(PHASE_LABELS);
        const vals = keys.map(function (k) { return Number((phaseAverages && phaseAverages[k]) || 0); });
        const maxVal = Math.max.apply(null, vals.concat([1]));
        const rowH = 34;
        const svgH = keys.length * rowH + 16;

        const bars = keys.map(function (k, idx) {
            const val = Number((phaseAverages && phaseAverages[k]) || 0);
            const isBn = bottleneckKey && bottleneckKey === k;
            const barMaxW = 240;
            const w = Math.max(val > 0 ? 4 : 0, (val / maxVal) * barMaxW);
            const y = 8 + idx * rowH;
            const barColor = isBn ? 'var(--warning)' : 'var(--accent)';
            return '<g>' +
                '<text x="4" y="' + (y + 17) + '" fill="var(--text-primary)" font-size="11.5" font-weight="' + (isBn ? '700' : '500') + '">' + esc(PHASE_LABELS[k]) + '</text>' +
                '<rect x="148" y="' + (y + 5) + '" width="' + barMaxW + '" height="16" rx="4" fill="var(--border)" fill-opacity="0.45"/>' +
                '<rect x="148" y="' + (y + 5) + '" width="' + w.toFixed(1) + '" height="16" rx="4" fill="' + barColor + '"/>' +
                '<text x="396" y="' + (y + 17) + '" fill="' + (isBn ? 'var(--warning)' : 'var(--text-secondary)') + '" font-size="11.5" font-weight="600">' + esc(val.toFixed(val % 1 === 0 ? 0 : 1)) + 's' + (isBn ? ' (usko grlo)' : '') + '</text>' +
            '</g>';
        }).join('');

        return '<svg class="chart-svg" viewBox="0 0 495 ' + svgH + '" style="width:100%; height:auto;" role="img" aria-label="Prosečno trajanje po fazama P1 do P6">' +
            bars +
        '</svg>';
    }

    function renderThroughputSvg(lanMbps, wanMbps) {
        const lan = Number(lanMbps || 0);
        const wan = Number(wanMbps || 0);
        const maxVal = Math.max(lan, wan, 1);
        const barMaxW = 260;
        const lanW = Math.max(lan > 0 ? 4 : 0, (lan / maxVal) * barMaxW);
        const wanW = Math.max(wan > 0 ? 4 : 0, (wan / maxVal) * barMaxW);

        return '<svg class="chart-svg" viewBox="0 0 440 94" style="width:100%; height:auto;" role="img" aria-label="LAN vs WAN protok">' +
            '<text x="4" y="27" fill="var(--text-primary)" font-size="12" font-weight="600">LAN keš</text>' +
            '<rect x="86" y="13" width="' + barMaxW + '" height="20" rx="5" fill="var(--border)" fill-opacity="0.45"/>' +
            '<rect x="86" y="13" width="' + lanW.toFixed(1) + '" height="20" rx="5" fill="var(--success)"/>' +
            '<text x="356" y="27" fill="var(--success)" font-size="12" font-weight="700">' + esc(lan) + ' Mbps</text>' +
            '<text x="4" y="67" fill="var(--text-primary)" font-size="12" font-weight="600">WAN mreža</text>' +
            '<rect x="86" y="53" width="' + barMaxW + '" height="20" rx="5" fill="var(--border)" fill-opacity="0.45"/>' +
            '<rect x="86" y="53" width="' + wanW.toFixed(1) + '" height="20" rx="5" fill="var(--accent)"/>' +
            '<text x="356" y="67" fill="var(--accent)" font-size="12" font-weight="700">' + esc(wan) + ' Mbps</text>' +
        '</svg>';
    }

    function renderBenchmark() {
        const host = document.getElementById('analytics-benchmark-section');
        if (!host) return;
        const d = state.benchmark;
        if (!d) {
            host.innerHTML =
                '<div class="panel"><div class="panel-header"><div class="panel-title">' + icon('analytics', 16) + '<span>WIS Benchmark Analitika</span></div></div>' +
                '<div class="panel-body"><div class="skeleton" style="height:180px;"></div></div></div>';
            return;
        }

        const cm = d.cache_metrics || {};
        const srVal = d.success_rate_pct;
        const hrVal = cm.cache_hit_ratio_pct;
        const savedMb = cm.saved_wan_mb !== undefined ? cm.saved_wan_mb : 0;
        const hits = cm.total_hits !== undefined ? cm.total_hits : 0;
        const misses = cm.total_misses !== undefined ? cm.total_misses : 0;
        const avgDur = d.avg_duration_seconds !== undefined ? d.avg_duration_seconds : 0;
        const p50 = d.p50_duration_seconds !== undefined ? d.p50_duration_seconds : 0;
        const p90 = d.p90_duration_seconds !== undefined ? d.p90_duration_seconds : 0;
        const bn = d.bottleneck_phase || 'N/A';

        host.innerHTML =
            '<div class="panel">' +
                '<div class="panel-header" style="flex-wrap:wrap; gap:8px;">' +
                    '<div class="panel-title">' + icon('analytics', 16) + '<span>WIS Benchmark Analitika</span></div>' +
                    '<div style="display:flex; gap:8px; align-items:center;">' +
                        '<span class="badge badge-warning">Usko grlo: ' + esc(bn) + '</span>' +
                        '<button type="button" class="btn btn-secondary btn-sm" id="analytics-refresh-btn">' + icon('refresh', 14) + '<span>Osveži</span></button>' +
                    '</div>' +
                '</div>' +
                '<div class="panel-body" style="display:flex; flex-direction:column; gap:16px;">' +
                    '<div class="kpi-grid">' +
                        '<div class="kpi-card">' +
                            '<div class="kpi-top"><span class="kpi-label">First-Pass Success</span><span class="kpi-icon">' + icon('checkCircle', 16) + '</span></div>' +
                            '<div class="kpi-value tabular-nums">' + esc(srVal !== null && srVal !== undefined ? srVal + '%' : 'N/A') + '</div>' +
                            '<div class="kpi-sub">' + esc(d.successful_installations || 0) + ' / ' + esc(d.total_installations || 0) + ' uspešnih instalacija</div>' +
                        '</div>' +
                        '<div class="kpi-card">' +
                            '<div class="kpi-top"><span class="kpi-label">Cache Hit Ratio</span><span class="kpi-icon">' + icon('layers', 16) + '</span></div>' +
                            '<div class="kpi-value tabular-nums">' + esc(hrVal !== null && hrVal !== undefined ? hrVal + '%' : 'N/A') + '</div>' +
                            '<div class="kpi-sub">Ušteđeno ' + esc(savedMb) + ' MB WAN (' + esc(hits) + ' hit / ' + esc(misses) + ' miss)</div>' +
                        '</div>' +
                        '<div class="kpi-card">' +
                            '<div class="kpi-top"><span class="kpi-label">Prosečno trajanje</span><span class="kpi-icon">' + icon('clock', 16) + '</span></div>' +
                            '<div class="kpi-value tabular-nums">' + esc(fmtDuration(avgDur)) + '</div>' +
                            '<div class="kpi-sub mono">P50: ' + esc(fmtDuration(p50)) + ' | P90: ' + esc(fmtDuration(p90)) + '</div>' +
                        '</div>' +
                        '<div class="kpi-card">' +
                            '<div class="kpi-top"><span class="kpi-label">LAN / WAN Protok</span><span class="kpi-icon">' + icon('activity', 16) + '</span></div>' +
                            '<div class="kpi-value tabular-nums">' + esc(cm.avg_lan_throughput_mbps || 0) + ' Mbps</div>' +
                            '<div class="kpi-sub">WAN prosek: ' + esc(cm.avg_wan_throughput_mbps || 0) + ' Mbps</div>' +
                        '</div>' +
                    '</div>' +
                    '<div class="grid-2">' +
                        '<div class="chart-box">' +
                            '<div class="chart-title">Uspešnost i iskorišćenost keša</div>' +
                            '<div style="display:flex; justify-content:space-around; align-items:center; flex-wrap:wrap; gap:16px; padding:8px 0;">' +
                                '<div style="text-align:center;">' + renderDonutSvg(srVal, 'var(--success)', 'First-Pass') + '</div>' +
                                '<div style="text-align:center;">' + renderDonutSvg(hrVal, 'var(--accent)', 'Cache Hit') + '</div>' +
                            '</div>' +
                        '</div>' +
                        '<div class="chart-box">' +
                            '<div class="chart-title">LAN vs WAN Throughput &amp; Percentili</div>' +
                            renderThroughputSvg(cm.avg_lan_throughput_mbps, cm.avg_wan_throughput_mbps) +
                            '<div class="kv-grid" style="margin-top:8px;">' +
                                '<div class="kv-item"><div class="kv-label">P50 (medijana)</div><div class="kv-val mono">' + esc(fmtDuration(p50)) + '</div></div>' +
                                '<div class="kv-item"><div class="kv-label">P90</div><div class="kv-val mono">' + esc(fmtDuration(p90)) + '</div></div>' +
                            '</div>' +
                        '</div>' +
                    '</div>' +
                    '<div class="chart-box">' +
                        '<div class="chart-title">Prosečno trajanje po fazama (P1 - P6)</div>' +
                        renderPhaseBarSvg(d.phase_averages_sec || {}, d.bottleneck_phase) +
                    '</div>' +
                '</div>' +
            '</div>';

        const rfBtn = document.getElementById('analytics-refresh-btn');
        if (rfBtn) rfBtn.addEventListener('click', load);
    }

    function renderVitals() {
        const host = document.getElementById('analytics-vitals-section');
        if (!host) return;
        const raw = state.statusData;
        if (!raw) {
            host.innerHTML =
                '<div class="panel"><div class="panel-header"><div class="panel-title">' + icon('server', 16) + '<span>Live Server Vitals</span></div></div>' +
                '<div class="panel-body"><div class="skeleton" style="height:140px;"></div></div></div>';
            return;
        }

        const vitals = raw.server_vitals || {};
        const disk = raw.disk_usage || {};
        const fc = vitals.fleet_counts || {};
        const storage = vitals.storage || {};

        const uptimeSec = vitals.uptime_sec !== undefined ? vitals.uptime_sec : raw.uptime_sec;
        const httpPort = vitals.http_port !== undefined ? vitals.http_port : '-';
        const udpPort = vitals.udp_port !== undefined ? vitals.udp_port : '-';
        const authReq = Boolean(vitals.auth_required);
        const adminAuth = Boolean(vitals.admin_authenticated);
        const publicUrlVal = String(vitals.public_url || raw.public_url || '').trim();
        const usedPct = Number(disk.used_pct || 0);
        const diskFillCls = disk.critical_disk_warning ? 'is-danger' : (disk.low_disk_warning ? 'is-warning' : 'is-success');

        const storageRows = Object.keys(STORAGE_LABELS).map(function (key) {
            const entry = storage[key] || {};
            const exists = Boolean(entry.exists);
            return '<tr>' +
                '<td data-label="Direktorijum"><strong class="text-primary">' + esc(STORAGE_LABELS[key]) + '</strong></td>' +
                '<td data-label="Putanja" class="mono text-muted" style="word-break:break-all;">' + esc(entry.path || '-') + '</td>' +
                '<td data-label="Status"><span class="badge ' + (exists ? 'badge-success' : 'badge-warning') + '">' + (exists ? 'Dostupan' : 'Ne postoji') + '</span></td>' +
                '<td data-label="Veličina" class="tabular-nums mono">' + esc(exists ? fmtBytes(entry.size_bytes || 0) : '-') + '</td>' +
            '</tr>';
        }).join('');

        host.innerHTML =
            '<div class="panel">' +
                '<div class="panel-header" style="flex-wrap:wrap; gap:8px;">' +
                    '<div class="panel-title">' + icon('server', 16) + '<span>Live Server Vitals</span></div>' +
                    '<div style="display:flex; gap:6px; flex-wrap:wrap;">' +
                        '<span class="badge ' + (authReq ? 'badge-accent' : 'badge-warning') + '">' + (authReq ? 'Admin token obavezan' : 'LAN bez tokena') + '</span>' +
                        '<span class="badge ' + (adminAuth ? 'badge-success' : 'badge-neutral') + '">' + (adminAuth ? 'Sesija autentifikovana' : 'Nije autentifikovano') + '</span>' +
                        (publicUrlVal ? '<span class="badge badge-success mono">HTTPS: ' + esc(publicUrlVal) + '</span>' : '<span class="badge badge-neutral">Samo LAN</span>') +
                    '</div>' +
                '</div>' +
                '<div class="panel-body" style="display:flex; flex-direction:column; gap:16px;">' +
                    '<div class="kpi-grid">' +
                        '<div class="kpi-card">' +
                            '<div class="kpi-top"><span class="kpi-label">Uptime</span><span class="kpi-icon">' + icon('clock', 16) + '</span></div>' +
                            '<div class="kpi-value tabular-nums">' + esc(uptimeSec !== undefined ? fmtDuration(uptimeSec) : '-') + '</div>' +
                            '<div class="kpi-sub mono">v' + esc(vitals.version || raw.version || '-') + '</div>' +
                        '</div>' +
                        '<div class="kpi-card">' +
                            '<div class="kpi-top"><span class="kpi-label">Mrežni portovi</span><span class="kpi-icon">' + icon('wifi', 16) + '</span></div>' +
                            '<div class="kpi-value mono">:' + esc(httpPort) + '</div>' +
                            '<div class="kpi-sub mono">HTTP ' + esc(httpPort) + ' | UDP discovery ' + esc(udpPort) + '</div>' +
                        '</div>' +
                        '<div class="kpi-card">' +
                            '<div class="kpi-top"><span class="kpi-label">Flota (uživo)</span><span class="kpi-icon">' + icon('fleet', 16) + '</span></div>' +
                            '<div class="kpi-value tabular-nums">' + esc(fc.total !== undefined ? fc.total : 0) + '</div>' +
                            '<div class="kpi-sub">Aktivno: ' + esc(fc.active || 0) + ' | Gotovo: ' + esc(fc.done || 0) + ' | Upoz.: ' + esc(fc.warnings || 0) + ' | AGY: ' + esc(fc.agy || 0) + '</div>' +
                        '</div>' +
                        '<div class="kpi-card">' +
                            '<div class="kpi-top"><span class="kpi-label">Slobodan disk</span><span class="kpi-icon">' + icon('harddrive', 16) + '</span></div>' +
                            '<div class="kpi-value tabular-nums">' + esc(disk.free_gb !== undefined ? disk.free_gb + ' GB' : '-') + '</div>' +
                            '<div class="kpi-sub">' + esc(usedPct) + '% zauzeto od ' + esc(fmtBytes(disk.total_bytes || 0)) + '</div>' +
                        '</div>' +
                    '</div>' +
                    '<div class="chart-box">' +
                        '<div class="chart-title">Zauzeće diska / skladišta</div>' +
                        '<div style="display:flex; justify-content:space-between; font-size:0.8rem; margin-bottom:6px;">' +
                            '<span class="mono text-secondary">' + esc(disk.path || '-') + '</span>' +
                            '<span class="mono">' + esc(fmtBytes(disk.used_bytes || 0)) + ' / ' + esc(fmtBytes(disk.total_bytes || 0)) + ' (' + esc(usedPct) + '%)</span>' +
                        '</div>' +
                        '<div class="progress-track" style="height:12px;"><div class="progress-fill ' + diskFillCls + '" style="width:' + esc(Math.max(0, Math.min(100, usedPct))) + '%;"></div></div>' +
                    '</div>' +
                    '<div class="table-wrap">' +
                        '<table class="data-table">' +
                            '<thead><tr><th>Direktorijum</th><th>Putanja</th><th>Status</th><th>Veličina</th></tr></thead>' +
                            '<tbody>' + storageRows + '</tbody>' +
                        '</table>' +
                    '</div>' +
                '</div>' +
            '</div>';
    }

    async function loadVitals(externalData) {
        if (externalData) {
            state.statusData = externalData;
            renderVitals();
            return;
        }
        try {
            const headers = {};
            const tok = WIS.getAdminToken ? WIS.getAdminToken() : '';
            if (tok) headers['X-ServisHub-Token'] = tok;
            const res = await WIS.api('/api/status', { headers: headers });
            if (!res.ok) throw new Error('HTTP ' + res.status);
            state.statusData = await res.json();
            renderVitals();
        } catch (err) {
            const host = document.getElementById('analytics-vitals-section');
            if (host) {
                host.innerHTML = '<div class="callout callout-danger">' + icon('xCircle', 16) + '<span>Greška pri očitavanju statusa servera: ' + esc(err.message) + '</span></div>';
            }
        }
    }

    async function loadBenchmark() {
        try {
            const res = await WIS.api('/api/benchmark/summary');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            state.benchmark = await res.json();
            renderBenchmark();
        } catch (err) {
            const host = document.getElementById('analytics-benchmark-section');
            if (host) {
                host.innerHTML = '<div class="callout callout-danger">' + icon('xCircle', 16) + '<span>Greška pri učitavanju benchmark analitike: ' + esc(err.message) + '</span></div>';
            }
        }
    }

    function load() {
        if (!state.initialized) {
            init();
        }
        const tasks = [loadBenchmark(), loadVitals()];
        if (window.UsersUI && typeof window.UsersUI.load === 'function') {
            tasks.push(window.UsersUI.load());
        }
        return Promise.all(tasks);
    }

    function init() {
        if (state.initialized) {
            return;
        }
        state.initialized = true;
        renderBenchmark();
        renderVitals();
    }

    window.AnalyticsUI = {
        init: init,
        load: load,
        loadVitals: loadVitals
    };
})(window, document);
