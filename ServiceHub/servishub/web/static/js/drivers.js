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

    const OEM_VENDORS = [
        { value: 'HP', label: 'HP' },
        { value: 'Dell', label: 'Dell' },
        { value: 'Lenovo', label: 'Lenovo' },
        { value: 'Fujitsu', label: 'Fujitsu' },
        { value: 'Microsoft', label: 'Microsoft (Surface)' }
    ];

    const state = {
        initialized: false,
        activeSubTab: 'pool',
        poolStats: null,
        manifests: [],
        manifestQuery: '',
        poolActionMsg: '',
        poolActionTone: 'info',
        poolBusy: false,
        profiles: [],
        profileDetails: {},
        profileLoadingDetails: {},
        profileQuery: '',
        expandedProfileKey: '',
        predictiveKnownModels: [],
        predictiveJobs: [],
        predictiveResultMsg: '',
        predictiveResultTone: 'info',
        predictiveBusy: false
    };

    function getSubTabEl(tab) {
        return document.getElementById('drivers-pane-' + tab);
    }

    function setPoolMessage(msg, tone) {
        state.poolActionMsg = msg || '';
        state.poolActionTone = tone || 'info';
        const box = document.getElementById('dp-action-callout');
        if (!box) {
            return;
        }
        if (!msg) {
            box.className = 'callout hidden';
            box.innerHTML = '';
            return;
        }
        const cls = tone === 'danger' ? 'callout-danger' : (tone === 'warning' ? 'callout-warning' : 'callout-info');
        const ic = tone === 'danger' ? 'xCircle' : (tone === 'warning' ? 'alert' : 'info');
        box.className = 'callout ' + cls;
        box.innerHTML = icon(ic, 16) + '<span>' + esc(msg) + '</span>';
    }

    function formatMbOrBytes(mbVal, bytesVal) {
        if (bytesVal !== undefined && bytesVal !== null && Number(bytesVal) >= 0) {
            return fmtBytes(Number(bytesVal));
        }
        const mb = Number(mbVal);
        if (!Number.isFinite(mb) || mb <= 0) {
            return '0 MB';
        }
        if (mb >= 1024) {
            return (mb / 1024).toFixed(2) + ' GB';
        }
        return mb.toFixed(mb >= 100 ? 0 : 1) + ' MB';
    }

    function renderPoolScaffold() {
        const pane = getSubTabEl('pool');
        if (!pane) {
            return;
        }
        const vendorOptions = OEM_VENDORS.map(function (v) {
            return '<option value="' + esc(v.value) + '">' + esc(v.label) + '</option>';
        }).join('');

        pane.innerHTML =
            '<div id="dp-kpi-grid" class="kpi-grid"></div>' +
            '<div id="dp-action-callout" class="callout hidden" style="margin-bottom:var(--space-4);"></div>' +
            '<div class="grid-2" style="margin-bottom:var(--space-4);">' +
                '<div class="panel">' +
                    '<div class="panel-header">' +
                        '<div class="panel-title">' + icon('layers', 16) + '<span>Održavanje Driver Pool-a</span></div>' +
                    '</div>' +
                    '<div class="panel-body" style="display:flex; flex-direction:column; gap:12px;">' +
                        '<div id="dp-catalog-badges" style="display:flex; flex-wrap:wrap; gap:6px;"></div>' +
                        '<div style="display:flex; flex-wrap:wrap; gap:8px;">' +
                            '<button type="button" class="btn btn-primary" id="dp-btn-sync">' + icon('refresh', 15) + '<span>Sinhronizuj Kataloge</span></button>' +
                            '<button type="button" class="btn btn-secondary" id="dp-btn-migrate">' + icon('layers', 15) + '<span>Migriraj Legacy</span></button>' +
                            '<button type="button" class="btn btn-warning" id="dp-btn-prune">' + icon('trash', 15) + '<span>Prune Zastarelih</span></button>' +
                        '</div>' +
                    '</div>' +
                '</div>' +
                '<div class="panel">' +
                    '<div class="panel-header">' +
                        '<div class="panel-title">' + icon('download', 16) + '<span>OEM Ingest u Pool</span></div>' +
                    '</div>' +
                    '<div class="panel-body" style="display:flex; flex-direction:column; gap:10px;">' +
                        '<div class="grid-2" style="gap:10px;">' +
                            '<div class="form-group">' +
                                '<label class="form-label" for="dp-oem-vendor">Proizvođač</label>' +
                                '<select id="dp-oem-vendor" class="select">' + vendorOptions + '</select>' +
                            '</div>' +
                            '<div class="form-group">' +
                                '<label class="form-label" for="dp-oem-model">Model / MTM kod</label>' +
                                '<input type="text" id="dp-oem-model" class="input" placeholder="npr. Latitude 5430 ili 21AJ">' +
                            '</div>' +
                        '</div>' +
                        '<div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">' +
                            '<span class="text-muted" style="font-size:0.78rem;">Ciljani OS: Windows 11 (asinhroni ingest)</span>' +
                            '<button type="button" class="btn btn-primary" id="dp-btn-ingest">' + icon('download', 15) + '<span>Preuzmi OEM Paket</span></button>' +
                        '</div>' +
                    '</div>' +
                '</div>' +
            '</div>' +
            '<div class="panel">' +
                '<div class="panel-header" style="flex-wrap:wrap; gap:10px;">' +
                    '<div class="panel-title">' + icon('table', 16) + '<span>Model Manifesti</span> <span class="badge badge-neutral mono" id="dp-manifests-count">0</span></div>' +
                    '<div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">' +
                        '<label class="search-box" style="min-width:220px;">' +
                            '<span class="search-box-icon">' + icon('search', 15) + '</span>' +
                            '<input type="search" id="dp-manifest-search" class="input" placeholder="Pretraži model, proizvođača ili izvor..." value="' + esc(state.manifestQuery) + '">' +
                        '</label>' +
                        '<button type="button" class="btn btn-secondary btn-sm" id="dp-btn-refresh">' + icon('refresh', 14) + '<span>Osveži</span></button>' +
                    '</div>' +
                '</div>' +
                '<div class="panel-body" style="padding:0;">' +
                    '<div id="dp-manifests-wrap"></div>' +
                '</div>' +
            '</div>';

        const syncBtn = document.getElementById('dp-btn-sync');
        const migrateBtn = document.getElementById('dp-btn-migrate');
        const pruneBtn = document.getElementById('dp-btn-prune');
        const ingestBtn = document.getElementById('dp-btn-ingest');
        const refreshBtn = document.getElementById('dp-btn-refresh');
        const searchEl = document.getElementById('dp-manifest-search');

        if (syncBtn) syncBtn.addEventListener('click', syncOemCatalogs);
        if (migrateBtn) migrateBtn.addEventListener('click', migrateLegacyToPool);
        if (pruneBtn) pruneBtn.addEventListener('click', pruneDriverPool);
        if (ingestBtn) ingestBtn.addEventListener('click', ingestOemPack);
        if (refreshBtn) refreshBtn.addEventListener('click', loadPool);
        if (searchEl) {
            searchEl.addEventListener('input', function () {
                state.manifestQuery = searchEl.value || '';
                renderManifestsTable();
            });
        }

        if (state.poolActionMsg) {
            setPoolMessage(state.poolActionMsg, state.poolActionTone);
        }
    }

    function renderPoolStats() {
        const grid = document.getElementById('dp-kpi-grid');
        const catWrap = document.getElementById('dp-catalog-badges');
        if (!grid) {
            return;
        }
        const s = state.poolStats;
        if (!s) {
            grid.innerHTML =
                '<div class="kpi-card"><div class="skeleton" style="height:56px;"></div></div>' +
                '<div class="kpi-card"><div class="skeleton" style="height:56px;"></div></div>' +
                '<div class="kpi-card"><div class="skeleton" style="height:56px;"></div></div>' +
                '<div class="kpi-card"><div class="skeleton" style="height:56px;"></div></div>';
            return;
        }

        const uniquePkg = s.unique_packages !== undefined ? s.unique_packages : 0;
        const sizeLabel = formatMbOrBytes(s.total_pool_mb, s.total_pool_bytes);
        const modelsCount = s.models_count !== undefined ? s.models_count : 0;
        const hwidWinners = s.hwid_winners_count !== undefined ? s.hwid_winners_count : 0;
        const dedupSaved = formatMbOrBytes(s.dedup_saved_mb, s.dedup_saved_bytes);
        const dedupHits = s.dedup_hits !== undefined ? s.dedup_hits : 0;
        const olderSkipped = s.older_skipped_count !== undefined ? s.older_skipped_count : 0;

        const cats = s.oem_catalogs && typeof s.oem_catalogs === 'object' ? s.oem_catalogs : {};
        const catKeys = Object.keys(cats);
        const syncedCount = catKeys.filter(function (k) { return cats[k] && cats[k].synced; }).length;
        const staleCount = catKeys.filter(function (k) { return cats[k] && cats[k].synced && cats[k].stale; }).length;

        let catalogMain = catKeys.length > 0 ? (syncedCount + ' / ' + catKeys.length) : 'N/A';
        let catalogSub = catKeys.length > 0
            ? (staleCount > 0 ? staleCount + ' zastarelih kataloga' : (syncedCount === catKeys.length ? 'Svi katalozi sinhronizovani' : 'Neki katalozi nisu sinhronizovani'))
            : 'Nema podataka o katalozima';

        grid.innerHTML =
            '<div class="kpi-card">' +
                '<div class="kpi-top"><span class="kpi-label">Jedinstveni paketi</span><span class="kpi-icon">' + icon('layers', 16) + '</span></div>' +
                '<div class="kpi-value tabular-nums">' + esc(uniquePkg) + '</div>' +
                '<div class="kpi-sub">' + esc(sizeLabel) + ' na disku</div>' +
            '</div>' +
            '<div class="kpi-card">' +
                '<div class="kpi-top"><span class="kpi-label">Pokriveni modeli</span><span class="kpi-icon">' + icon('cpu', 16) + '</span></div>' +
                '<div class="kpi-value tabular-nums">' + esc(modelsCount) + '</div>' +
                '<div class="kpi-sub">' + esc(hwidWinners) + ' HWID pobednika</div>' +
            '</div>' +
            '<div class="kpi-card">' +
                '<div class="kpi-top"><span class="kpi-label">Ušteda deduplikacijom</span><span class="kpi-icon">' + icon('harddrive', 16) + '</span></div>' +
                '<div class="kpi-value tabular-nums">' + esc(dedupSaved) + '</div>' +
                '<div class="kpi-sub">' + esc(dedupHits) + ' CAS pogodaka | ' + esc(olderSkipped) + ' starijih preskočeno</div>' +
            '</div>' +
            '<div class="kpi-card">' +
                '<div class="kpi-top"><span class="kpi-label">OEM Katalozi</span><span class="kpi-icon">' + icon('shield', 16) + '</span></div>' +
                '<div class="kpi-value tabular-nums">' + esc(catalogMain) + '</div>' +
                '<div class="kpi-sub">' + esc(catalogSub) + '</div>' +
            '</div>';

        if (catWrap) {
            if (catKeys.length === 0) {
                catWrap.innerHTML = '<span class="badge badge-neutral">Nema podataka o OEM katalozima</span>';
            } else {
                catWrap.innerHTML = catKeys.map(function (k) {
                    const info = cats[k] || {};
                    const cls = info.synced ? (info.stale ? 'badge-warning' : 'badge-success') : 'badge-neutral';
                    const entries = info.entries_count !== undefined ? info.entries_count : 0;
                    const suffix = info.synced ? (info.stale ? ' (zastareo)' : ' (aktivan)') : ' (nesinhronizovan)';
                    return '<span class="badge ' + cls + ' mono">' + esc(k.toUpperCase()) + ': ' + esc(entries) + esc(suffix) + '</span>';
                }).join('');
            }
        }
    }

    function renderManifestsTable() {
        const wrap = document.getElementById('dp-manifests-wrap');
        const cntEl = document.getElementById('dp-manifests-count');
        if (!wrap) {
            return;
        }
        const q = (state.manifestQuery || '').trim().toLowerCase();
        const filtered = state.manifests.filter(function (m) {
            if (!q) return true;
            const hay = [
                m.model || '',
                m.manufacturer || '',
                (Array.isArray(m.sources) ? m.sources.join(' ') : '')
            ].join(' ').toLowerCase();
            return hay.includes(q);
        });

        if (cntEl) {
            cntEl.textContent = filtered.length + ' / ' + state.manifests.length;
        }

        if (filtered.length === 0) {
            wrap.innerHTML =
                '<div class="empty-state">' +
                    icon('layers', 24) +
                    '<div>' + (state.manifests.length === 0 ? 'Nema manifesta u Driver Pool-u.' : 'Nema manifesta koji odgovaraju pretrazi.') + '</div>' +
                '</div>';
            return;
        }

        const rows = filtered.map(function (m) {
            const sources = Array.isArray(m.sources) && m.sources.length > 0
                ? m.sources.map(function (src) {
                    return '<span class="badge badge-neutral mono">' + esc(src) + '</span>';
                }).join(' ')
                : '<span class="text-muted">-</span>';
            const sizeText = formatMbOrBytes(m.total_mb, m.total_bytes);
            const updated = m.updated_at ? fmtDateTime(m.updated_at) : '-';
            return '<tr>' +
                '<td data-label="Model"><strong class="text-primary">' + esc(m.model || '-') + '</strong></td>' +
                '<td data-label="Proizvođač">' + esc(m.manufacturer || '-') + '</td>' +
                '<td data-label="Paketi" class="tabular-nums">' + esc(m.package_count !== undefined ? m.package_count : 0) + '</td>' +
                '<td data-label="Izvori"><div style="display:flex; flex-wrap:wrap; gap:4px;">' + sources + '</div></td>' +
                '<td data-label="Veličina" class="tabular-nums">' + esc(sizeText) + '</td>' +
                '<td data-label="Ažurirano" class="mono text-muted">' + esc(updated) + '</td>' +
            '</tr>';
        }).join('');

        wrap.innerHTML =
            '<div class="table-wrap">' +
                '<table class="data-table">' +
                    '<thead><tr>' +
                        '<th>Model</th><th>Proizvođač</th><th>Paketi</th><th>Izvori</th><th>Veličina</th><th>Ažurirano</th>' +
                    '</tr></thead>' +
                    '<tbody>' + rows + '</tbody>' +
                '</table>' +
            '</div>';
    }

    async function loadPool() {
        if (!document.getElementById('dp-kpi-grid')) {
            renderPoolScaffold();
        }
        try {
            const results = await Promise.all([
                WIS.api('/api/drivers/pool/stats').then(function (r) {
                    if (!r.ok) throw new Error('HTTP ' + r.status + ' (pool stats)');
                    return r.json();
                }),
                WIS.api('/api/drivers/pool/manifests').then(function (r) {
                    if (!r.ok) throw new Error('HTTP ' + r.status + ' (pool manifests)');
                    return r.json();
                })
            ]);
            state.poolStats = results[0] || {};
            state.manifests = (results[1] && Array.isArray(results[1].manifests)) ? results[1].manifests : [];
            renderPoolStats();
            renderManifestsTable();
        } catch (err) {
            setPoolMessage('Greška pri učitavanju Driver Pool podataka: ' + err.message, 'danger');
            const grid = document.getElementById('dp-kpi-grid');
            if (grid && !state.poolStats) {
                grid.innerHTML = '<div class="callout callout-danger" style="grid-column:1/-1;">' + icon('xCircle', 16) + '<span>' + esc(err.message) + '</span></div>';
            }
        }
    }

    function setPoolBusy(busy) {
        state.poolBusy = busy;
        ['dp-btn-sync', 'dp-btn-migrate', 'dp-btn-prune', 'dp-btn-ingest'].forEach(function (id) {
            const el = document.getElementById(id);
            if (el) el.disabled = Boolean(busy);
        });
    }

    async function syncOemCatalogs() {
        setPoolBusy(true);
        setPoolMessage('Sinhronizacija OEM kataloga je u toku...', 'info');
        try {
            const res = await WIS.adminFetch('/api/drivers/pool/sync-catalogs', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ vendor: 'all', force: true })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            const cats = data.catalogs || {};
            const summary = Object.keys(cats).map(function (k) {
                const c = cats[k] || {};
                return k.toUpperCase() + ': ' + (c.entries_count !== undefined ? c.entries_count : (c.status || 'ok'));
            }).join(' | ');
            setPoolMessage('OEM katalozi sinhronizovani' + (summary ? ': ' + summary : '.'), 'info');
            showToast('OEM katalozi su uspešno sinhronizovani.', 'success');
            await loadPool();
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                setPoolMessage('Sinhronizacija otkazana (nedostaje admin token).', 'warning');
            } else {
                setPoolMessage('Greška pri sinhronizaciji kataloga: ' + err.message, 'danger');
                showToast('Greška: ' + err.message, 'error');
            }
        } finally {
            setPoolBusy(false);
        }
    }

    async function migrateLegacyToPool() {
        setPoolBusy(true);
        setPoolMessage('Pokretanje migracije postojećih arhiva u Driver Pool...', 'info');
        try {
            const res = await WIS.adminFetch('/api/drivers/pool/migrate', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ async_mode: true })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            setPoolMessage('Migracija postojećih arhiva je pokrenuta u pozadini. Osvežite prikaz za par sekundi.', 'info');
            showToast('Migracija u Driver Pool je pokrenuta.', 'success');
            window.setTimeout(loadPool, 3500);
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                setPoolMessage('Migracija otkazana (nedostaje admin token).', 'warning');
            } else {
                setPoolMessage('Greška pri migraciji: ' + err.message, 'danger');
                showToast('Greška: ' + err.message, 'error');
            }
        } finally {
            setPoolBusy(false);
        }
    }

    async function pruneDriverPool() {
        const confirmed = await WIS.confirmAction({
            title: 'Prune zastarelih drajvera',
            message: 'Da li želite da uklonite nekorišćene i zastarele pakete i bundle-ove iz jedinstvenog Driver Pool-a?',
            confirmLabel: 'Pokreni prune',
            cancelLabel: 'Otkaži',
            variant: 'warning'
        });
        if (!confirmed) {
            return;
        }
        setPoolBusy(true);
        setPoolMessage('Čišćenje zastarelih i nekorišćenih paketa u toku...', 'info');
        try {
            const res = await WIS.adminFetch('/api/drivers/pool/prune', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({})
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            const freed = data.freed_mb !== undefined ? data.freed_mb + ' MB' : fmtBytes(data.freed_bytes || 0);
            const remPkg = data.removed_packages !== undefined ? data.removed_packages : 0;
            const remBundles = data.removed_bundles !== undefined ? data.removed_bundles : 0;
            setPoolMessage('Uklonjeno ' + remPkg + ' paketa i ' + remBundles + ' bundle-ova (oslobođeno ' + freed + ').', 'info');
            showToast('Driver Pool očišćen (' + freed + ' oslobođeno).', 'success');
            await loadPool();
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                setPoolMessage('Čišćenje otkazano (nedostaje admin token).', 'warning');
            } else {
                setPoolMessage('Greška pri čišćenju Pool-a: ' + err.message, 'danger');
                showToast('Greška: ' + err.message, 'error');
            }
        } finally {
            setPoolBusy(false);
        }
    }

    async function ingestOemPack() {
        const vendorEl = document.getElementById('dp-oem-vendor');
        const modelEl = document.getElementById('dp-oem-model');
        const manufacturer = vendorEl ? String(vendorEl.value || '').trim() : '';
        const model = modelEl ? String(modelEl.value || '').trim() : '';
        if (!model) {
            showToast('Unesite naziv modela ili MTM kod.', 'warning');
            if (modelEl) modelEl.focus();
            return;
        }

        setPoolBusy(true);
        setPoolMessage('Pokretanje OEM ingest zadatka za ' + manufacturer + ' ' + model + '...', 'info');
        try {
            const res = await WIS.adminFetch('/api/drivers/pool/ingest-oem', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    manufacturer: manufacturer,
                    model: model,
                    os_ver: 'win11',
                    async_mode: true
                })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            const jobId = data.job && data.job.job_id ? ' (' + data.job.job_id + ')' : '';
            setPoolMessage('OEM ingest pokrenut u pozadini' + jobId + ' za ' + manufacturer + ' ' + model + '.', 'info');
            showToast('OEM preuzimanje pokrenuto za ' + manufacturer + ' ' + model + '.', 'success');
            window.setTimeout(loadPool, 4000);
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                setPoolMessage('OEM ingest otkazan (nedostaje admin token).', 'warning');
            } else {
                setPoolMessage('Greška pri OEM ingestu: ' + err.message, 'danger');
                showToast('Greška: ' + err.message, 'error');
            }
        } finally {
            setPoolBusy(false);
        }
    }

    // =========================================================================
    // Pod-tab 2: Profili Modela & DNA Editor
    // =========================================================================
    function renderProfilesScaffold() {
        const pane = getSubTabEl('profiles');
        if (!pane) {
            return;
        }
        pane.innerHTML =
            '<div class="panel">' +
                '<div class="panel-header" style="flex-wrap:wrap; gap:10px;">' +
                    '<div class="panel-title">' + icon('cpu', 16) + '<span>Model Profili &amp; DNA Editor</span> <span class="badge badge-neutral mono" id="mp-count">0</span></div>' +
                    '<div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">' +
                        '<label class="search-box" style="min-width:240px;">' +
                            '<span class="search-box-icon">' + icon('search', 15) + '</span>' +
                            '<input type="search" id="mp-search-input" class="input" placeholder="Pretraži po modelu ili proizvođaču..." value="' + esc(state.profileQuery) + '">' +
                        '</label>' +
                        '<button type="button" class="btn btn-secondary btn-sm" id="mp-btn-refresh">' + icon('refresh', 14) + '<span>Osveži</span></button>' +
                    '</div>' +
                '</div>' +
                '<div class="panel-body" style="padding:0;" id="mp-table-wrap"></div>' +
            '</div>';

        const searchEl = document.getElementById('mp-search-input');
        const refreshEl = document.getElementById('mp-btn-refresh');
        if (searchEl) {
            searchEl.addEventListener('input', function () {
                state.profileQuery = searchEl.value || '';
                renderProfilesTable();
            });
        }
        if (refreshEl) {
            refreshEl.addEventListener('click', loadProfiles);
        }
    }

    function fetchProfileDetail(modelName, forceRender) {
        if (!modelName) {
            return Promise.resolve(null);
        }
        if (state.profileLoadingDetails[modelName]) {
            return Promise.resolve(state.profileDetails[modelName] || null);
        }
        state.profileLoadingDetails[modelName] = true;
        return WIS.api('/api/model-profile?model=' + encodeURIComponent(modelName))
            .then(function (r) {
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return r.json();
            })
            .then(function (detail) {
                state.profileDetails[modelName] = detail || {};
                if (forceRender) {
                    renderProfilesTable();
                }
                return detail;
            })
            .catch(function () {
                return null;
            })
            .finally(function () {
                delete state.profileLoadingDetails[modelName];
            });
    }

    function renderKeyboardSummary(summary, detail) {
        const kb = detail && detail.keyboard && typeof detail.keyboard === 'object' ? detail.keyboard : null;
        const confirmed = kb ? Boolean(kb.confirmed) : Boolean(summary.keyboard_confirmed);
        const badges = [];
        if (kb && kb.base_layout) {
            badges.push('<span class="badge badge-neutral mono">' + esc(kb.base_layout) + '</span>');
        }
        if (kb && kb.is_iso !== undefined && kb.is_iso !== null) {
            badges.push('<span class="badge badge-neutral">' + (kb.is_iso ? 'ISO' : 'ANSI') + '</span>');
        }
        if (kb && kb.has_numpad !== undefined && kb.has_numpad !== null) {
            badges.push('<span class="badge badge-neutral">' + (kb.has_numpad ? 'Numpad' : 'Bez numpada') + '</span>');
        }
        badges.push('<span class="badge ' + (confirmed ? 'badge-success' : 'badge-warning') + '">' + (confirmed ? 'Potvrđeno' : 'Nepotvrđeno') + '</span>');
        return '<div style="display:flex; flex-wrap:wrap; gap:4px;">' + badges.join('') + '</div>';
    }

    function renderUsbSummary(detail) {
        const usb = detail && detail.usb && typeof detail.usb === 'object' ? detail.usb : null;
        if (!usb) {
            return '<span class="text-muted">-</span>';
        }
        const portVal = (usb.port_count !== undefined && usb.port_count !== null) ? usb.port_count : '-';
        const isManual = usb.manual_override === true || usb.source === 'manual_override';
        return '<div style="display:flex; flex-wrap:wrap; gap:4px; align-items:center;">' +
            '<span class="badge badge-neutral mono">' + esc(portVal) + ' portova</span>' +
            (isManual ? '<span class="badge badge-accent">override</span>' : '') +
        '</div>';
    }

    function renderProfilesTable() {
        const wrap = document.getElementById('mp-table-wrap');
        const cntEl = document.getElementById('mp-count');
        if (!wrap) {
            return;
        }
        const q = (state.profileQuery || '').trim().toLowerCase();
        const filtered = state.profiles.filter(function (p) {
            if (!q) return true;
            const hay = [
                p.model || '',
                p.manufacturer || '',
                p.normalized_model || '',
                (Array.isArray(p.aliases) ? p.aliases.join(' ') : '')
            ].join(' ').toLowerCase();
            return hay.includes(q);
        });

        if (cntEl) {
            cntEl.textContent = filtered.length + ' / ' + state.profiles.length;
        }

        if (filtered.length === 0) {
            wrap.innerHTML =
                '<div class="empty-state">' +
                    icon('cpu', 24) +
                    '<div>' + (state.profiles.length === 0 ? 'Nema sačuvanih profila modela.' : 'Nema profila koji odgovaraju pretrazi.') + '</div>' +
                '</div>';
            return;
        }

        let html = '';
        filtered.forEach(function (p) {
            const key = p.normalized_model || p.model;
            const isOpen = state.expandedProfileKey === key;
            const detail = state.profileDetails[p.model] || null;
            const hwCount = p.known_hwids_count !== undefined ? p.known_hwids_count : 0;
            const dnaUpdated = p.dna_updated_at ? fmtDateTime(p.dna_updated_at) : '-';
            const osPref = p.preferred_os_build || '-';

            html += '<tr class="is-clickable' + (isOpen ? ' is-selected' : '') + '" data-profile-row="' + esc(key) + '" data-profile-model="' + esc(p.model) + '">' +
                '<td data-label="Model">' +
                    '<strong class="text-primary">' + esc(p.model) + '</strong>' +
                    (p.manufacturer ? '<div class="text-muted" style="font-size:0.76rem;">' + esc(p.manufacturer) + '</div>' : '') +
                '</td>' +
                '<td data-label="DNA Otisak">' +
                    '<div style="display:flex; flex-wrap:wrap; gap:4px; align-items:center;">' +
                        '<span class="badge badge-accent mono">' + esc(hwCount) + ' HWID</span>' +
                        '<span class="badge badge-neutral mono">' + esc(osPref) + '</span>' +
                    '</div>' +
                    '<div class="text-muted mono" style="font-size:0.72rem; margin-top:2px;">' + esc(dnaUpdated) + '</div>' +
                '</td>' +
                '<td data-label="Tastatura">' + renderKeyboardSummary(p, detail) + '</td>' +
                '<td data-label="USB Portovi">' + renderUsbSummary(detail) + '</td>' +
                '<td data-label="Akcija">' +
                    '<button type="button" class="btn btn-secondary btn-sm" data-toggle-editor="' + esc(key) + '" data-profile-model="' + esc(p.model) + '">' +
                        icon(isOpen ? 'close' : 'note', 14) +
                        '<span>' + (isOpen ? 'Zatvori' : 'Uredi') + '</span>' +
                    '</button>' +
                '</td>' +
            '</tr>';

            if (isOpen) {
                const kb = (detail && detail.keyboard) ? detail.keyboard : {};
                const usb = (detail && detail.usb) ? detail.usb : {};
                const baseLayout = kb.base_layout || '';
                const isIso = kb.is_iso === true;
                const hasNumpad = kb.has_numpad === true;
                const portCountVal = (usb.port_count !== undefined && usb.port_count !== null) ? String(usb.port_count) : '';
                const isManual = usb.manual_override === true || usb.source === 'manual_override';
                const loadingNote = !detail
                    ? '<div class="text-muted" style="font-size:0.8rem; margin-bottom:10px;">Učitavanje detalja profila...</div>'
                    : '';

                html += '<tr><td colspan="5" data-label="Editor profila" style="background:var(--bg-surface-2); padding:16px;">' +
                    loadingNote +
                    '<div class="grid-2" style="gap:16px;">' +
                        '<div class="panel">' +
                            '<div class="panel-header"><div class="panel-title">' + icon('command', 15) + '<span>Tastatura Override</span></div></div>' +
                            '<div class="panel-body" style="display:flex; flex-direction:column; gap:10px;">' +
                                '<div class="form-group">' +
                                    '<label class="form-label">Base layout</label>' +
                                    '<input type="text" class="input mono" data-kb-layout="' + esc(key) + '" placeholder="npr. SR-Latn, US, DE" value="' + esc(baseLayout) + '">' +
                                '</div>' +
                                '<div style="display:flex; flex-wrap:wrap; gap:14px;">' +
                                    '<label class="checkbox-row"><input type="checkbox" data-kb-iso="' + esc(key) + '"' + (isIso ? ' checked' : '') + '><span>ISO raspored</span></label>' +
                                    '<label class="checkbox-row"><input type="checkbox" data-kb-numpad="' + esc(key) + '"' + (hasNumpad ? ' checked' : '') + '><span>Ima numpad</span></label>' +
                                '</div>' +
                                '<div style="display:flex; justify-content:flex-end;">' +
                                    '<button type="button" class="btn btn-primary btn-sm" data-save-kb="' + esc(key) + '" data-profile-model="' + esc(p.model) + '">' + icon('check', 14) + '<span>Sačuvaj Tastaturu</span></button>' +
                                '</div>' +
                            '</div>' +
                        '</div>' +
                        '<div class="panel">' +
                            '<div class="panel-header"><div class="panel-title">' + icon('usb', 15) + '<span>USB Portovi Override</span></div></div>' +
                            '<div class="panel-body" style="display:flex; flex-direction:column; gap:10px;">' +
                                '<div class="form-group">' +
                                    '<label class="form-label">Broj USB portova (1 - 64)</label>' +
                                    '<input type="number" min="1" max="64" class="input mono" data-usb-count="' + esc(key) + '" placeholder="npr. 4" value="' + esc(portCountVal) + '">' +
                                '</div>' +
                                '<div class="text-muted" style="font-size:0.78rem;">Status: ' + (isManual ? 'Ručni override' : (usb.source ? esc(usb.source) : 'Nije podešeno')) + '</div>' +
                                '<div style="display:flex; justify-content:flex-end;">' +
                                    '<button type="button" class="btn btn-primary btn-sm" data-save-usb="' + esc(key) + '" data-profile-model="' + esc(p.model) + '">' + icon('check', 14) + '<span>Sačuvaj USB Override</span></button>' +
                                '</div>' +
                            '</div>' +
                        '</div>' +
                    '</div>' +
                '</td></tr>';
            }
        });

        wrap.innerHTML =
            '<div class="table-wrap">' +
                '<table class="data-table">' +
                    '<thead><tr>' +
                        '<th>Model</th><th>DNA Otisak</th><th>Tastatura</th><th>USB Portovi</th><th>Akcija</th>' +
                    '</tr></thead>' +
                    '<tbody>' + html + '</tbody>' +
                '</table>' +
            '</div>';

        wrap.querySelectorAll('[data-toggle-editor]').forEach(function (btn) {
            btn.addEventListener('click', function (ev) {
                ev.stopPropagation();
                toggleProfileEditor(btn.getAttribute('data-toggle-editor'), btn.getAttribute('data-profile-model'));
            });
        });
        wrap.querySelectorAll('[data-profile-row]').forEach(function (row) {
            row.addEventListener('click', function () {
                toggleProfileEditor(row.getAttribute('data-profile-row'), row.getAttribute('data-profile-model'));
            });
        });
        wrap.querySelectorAll('[data-save-kb]').forEach(function (btn) {
            btn.addEventListener('click', function (ev) {
                ev.stopPropagation();
                saveKeyboardOverride(btn.getAttribute('data-save-kb'), btn.getAttribute('data-profile-model'), btn);
            });
        });
        wrap.querySelectorAll('[data-save-usb]').forEach(function (btn) {
            btn.addEventListener('click', function (ev) {
                ev.stopPropagation();
                saveUsbOverride(btn.getAttribute('data-save-usb'), btn.getAttribute('data-profile-model'), btn);
            });
        });
    }

    function toggleProfileEditor(key, modelName) {
        if (state.expandedProfileKey === key) {
            state.expandedProfileKey = '';
            renderProfilesTable();
            return;
        }
        state.expandedProfileKey = key;
        renderProfilesTable();
        fetchProfileDetail(modelName, true);
    }

    function queryAttrInput(attr, val) {
        const list = document.querySelectorAll('[' + attr + ']');
        for (let i = 0; i < list.length; i++) {
            if (list[i].getAttribute(attr) === val) return list[i];
        }
        return null;
    }

    async function saveKeyboardOverride(key, modelName, btnEl) {
        const layoutEl = queryAttrInput('data-kb-layout', key);
        const isoEl = queryAttrInput('data-kb-iso', key);
        const numpadEl = queryAttrInput('data-kb-numpad', key);
        const baseLayout = layoutEl ? String(layoutEl.value || '').trim() : '';
        const isIso = isoEl ? Boolean(isoEl.checked) : false;
        const hasNumpad = numpadEl ? Boolean(numpadEl.checked) : false;

        if (btnEl) btnEl.disabled = true;
        try {
            const res = await WIS.adminFetch('/api/model-profile/keyboard', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    model: modelName,
                    base_layout: baseLayout || null,
                    is_iso: isIso,
                    has_numpad: hasNumpad,
                    confirmed: true,
                    by: 'serviser'
                })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            if (data.profile) {
                state.profileDetails[modelName] = data.profile;
            }
            showToast('Raspored tastature sačuvan za ' + modelName + '.', 'success');
            await loadProfiles();
        } catch (err) {
            if (!err || err.code !== 'ADMIN_AUTH_CANCELLED') {
                showToast('Greška pri čuvanju tastature: ' + err.message, 'error');
            }
        } finally {
            if (btnEl) btnEl.disabled = false;
        }
    }

    async function saveUsbOverride(key, modelName, btnEl) {
        const countEl = queryAttrInput('data-usb-count', key);
        const rawVal = countEl ? String(countEl.value || '').trim() : '';
        const portCount = parseInt(rawVal, 10);
        if (!Number.isFinite(portCount) || portCount < 1 || portCount > 64) {
            showToast('Unesite validan broj USB portova (1 - 64).', 'warning');
            if (countEl) countEl.focus();
            return;
        }

        if (btnEl) btnEl.disabled = true;
        try {
            const res = await WIS.adminFetch('/api/model-profile/usb', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    model: modelName,
                    port_count: portCount,
                    manual_override: true,
                    by: 'serviser'
                })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            if (data.profile) {
                state.profileDetails[modelName] = data.profile;
            }
            showToast('USB override sačuvan za ' + modelName + ' (' + portCount + ' portova).', 'success');
            await loadProfiles();
        } catch (err) {
            if (!err || err.code !== 'ADMIN_AUTH_CANCELLED') {
                showToast('Greška pri čuvanju USB override: ' + err.message, 'error');
            }
        } finally {
            if (btnEl) btnEl.disabled = false;
        }
    }

    async function loadProfiles() {
        if (!document.getElementById('mp-table-wrap')) {
            renderProfilesScaffold();
        }
        try {
            const res = await WIS.api('/api/model-profiles');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            state.profiles = Array.isArray(data.profiles) ? data.profiles : [];
            renderProfilesTable();
            // Učitaj realne detalje tastature/USB za prvih 15 profila (bez blokiranja tabele)
            state.profiles.slice(0, 15).forEach(function (p) {
                if (p && p.model && !state.profileDetails[p.model]) {
                    fetchProfileDetail(p.model, true);
                }
            });
        } catch (err) {
            const wrap = document.getElementById('mp-table-wrap');
            if (wrap) {
                wrap.innerHTML = '<div class="callout callout-danger" style="margin:16px;">' + icon('xCircle', 16) + '<span>Greška pri učitavanju profila modela: ' + esc(err.message) + '</span></div>';
            }
        }
    }

    // =========================================================================
    // Pod-tab 3: Predictive Pre-Arrival
    // =========================================================================
    function renderPredictiveScaffold() {
        const pane = getSubTabEl('predictive');
        if (!pane) {
            return;
        }
        pane.innerHTML =
            '<div class="panel" style="margin-bottom:var(--space-4);">' +
                '<div class="panel-header">' +
                    '<div class="panel-title">' + icon('shield', 16) + '<span>Najava uređaja (Pre-Arrival Pre-Warm)</span></div>' +
                '</div>' +
                '<div class="panel-body" style="display:flex; flex-direction:column; gap:12px;">' +
                    '<div class="grid-3" style="gap:10px;">' +
                        '<div class="form-group">' +
                            '<label class="form-label" for="pw-manufacturer">Proizvođač</label>' +
                            '<input type="text" id="pw-manufacturer" class="input" placeholder="npr. Lenovo, HP, Dell">' +
                        '</div>' +
                        '<div class="form-group">' +
                            '<label class="form-label" for="pw-model">Model / SKU</label>' +
                            '<input type="text" id="pw-model" class="input" placeholder="npr. ThinkPad T14 Gen 3">' +
                        '</div>' +
                        '<div class="form-group">' +
                            '<label class="form-label" for="pw-serial">Serijski broj</label>' +
                            '<input type="text" id="pw-serial" class="input mono" placeholder="npr. PF3XXXXX">' +
                        '</div>' +
                    '</div>' +
                    '<div style="display:flex; align-items:flex-end; justify-content:space-between; gap:12px; flex-wrap:wrap;">' +
                        '<div class="form-group" style="min-width:180px;">' +
                            '<label class="form-label" for="pw-os-build">Ciljani OS Build</label>' +
                            '<select id="pw-os-build" class="select">' +
                                '<option value="24H2">Windows 11 24H2</option>' +
                                '<option value="25H2">Windows 11 25H2</option>' +
                                '<option value="23H2">Windows 11 23H2</option>' +
                            '</select>' +
                        '</div>' +
                        '<div style="display:flex; gap:8px;">' +
                            '<button type="button" class="btn btn-secondary" id="pw-btn-refresh">' + icon('refresh', 15) + '<span>Osveži</span></button>' +
                            '<button type="button" class="btn btn-primary" id="pw-btn-prewarm">' + icon('zap', 15) + '<span>Pokreni Pre-Warm</span></button>' +
                        '</div>' +
                    '</div>' +
                    '<div id="pw-result-callout" class="callout hidden"></div>' +
                '</div>' +
            '</div>' +
            '<div class="grid-2">' +
                '<div class="panel">' +
                    '<div class="panel-header">' +
                        '<div class="panel-title">' + icon('cpu', 16) + '<span>Naučeni Model DNA modeli</span> <span class="badge badge-neutral mono" id="pw-models-count">0</span></div>' +
                    '</div>' +
                    '<div class="panel-body" style="padding:0;" id="pw-models-wrap"></div>' +
                '</div>' +
                '<div class="panel">' +
                    '<div class="panel-header">' +
                        '<div class="panel-title">' + icon('clock', 16) + '<span>Pre-Warm Zadaci</span> <span class="badge badge-neutral mono" id="pw-jobs-count">0</span></div>' +
                    '</div>' +
                    '<div class="panel-body" style="padding:0;" id="pw-jobs-wrap"></div>' +
                '</div>' +
            '</div>';

        const prewarmBtn = document.getElementById('pw-btn-prewarm');
        const refreshBtn = document.getElementById('pw-btn-refresh');
        if (prewarmBtn) prewarmBtn.addEventListener('click', runPrewarm);
        if (refreshBtn) refreshBtn.addEventListener('click', loadPredictive);

        if (state.predictiveResultMsg) {
            setPredictiveMessage(state.predictiveResultMsg, state.predictiveResultTone);
        }
    }

    function setPredictiveMessage(msg, tone) {
        state.predictiveResultMsg = msg || '';
        state.predictiveResultTone = tone || 'info';
        const box = document.getElementById('pw-result-callout');
        if (!box) return;
        if (!msg) {
            box.className = 'callout hidden';
            box.innerHTML = '';
            return;
        }
        const cls = tone === 'danger' ? 'callout-danger' : (tone === 'warning' ? 'callout-warning' : 'callout-info');
        const ic = tone === 'danger' ? 'xCircle' : (tone === 'warning' ? 'alert' : 'info');
        box.className = 'callout ' + cls;
        box.innerHTML = icon(ic, 16) + '<span>' + esc(msg) + '</span>';
    }

    function renderPredictiveTables() {
        const modelsCnt = document.getElementById('pw-models-count');
        const jobsCnt = document.getElementById('pw-jobs-count');
        const modelsWrap = document.getElementById('pw-models-wrap');
        const jobsWrap = document.getElementById('pw-jobs-wrap');

        if (modelsCnt) modelsCnt.textContent = String(state.predictiveKnownModels.length);
        if (jobsCnt) jobsCnt.textContent = String(state.predictiveJobs.length);

        if (modelsWrap) {
            if (state.predictiveKnownModels.length === 0) {
                modelsWrap.innerHTML = '<div class="empty-state">' + icon('cpu', 22) + '<div>Nema naučenih Model DNA profila.</div></div>';
            } else {
                const mRows = state.predictiveKnownModels.map(function (m) {
                    const label = (m.manufacturer ? m.manufacturer + ' ' : '') + (m.model || '-');
                    return '<tr>' +
                        '<td data-label="Model"><strong class="text-primary">' + esc(label) + '</strong></td>' +
                        '<td data-label="HWID"><span class="badge badge-accent mono">' + esc(m.known_hwids_count !== undefined ? m.known_hwids_count : 0) + ' HWID</span></td>' +
                        '<td data-label="OS Build" class="mono">' + esc(m.preferred_os_build || '-') + '</td>' +
                    '</tr>';
                }).join('');
                modelsWrap.innerHTML =
                    '<div class="table-wrap"><table class="data-table">' +
                        '<thead><tr><th>Model</th><th>HWID</th><th>OS Build</th></tr></thead>' +
                        '<tbody>' + mRows + '</tbody>' +
                    '</table></div>';
            }
        }

        if (jobsWrap) {
            if (state.predictiveJobs.length === 0) {
                jobsWrap.innerHTML = '<div class="empty-state">' + icon('clock', 22) + '<div>Nema pre-arrival zadataka.</div></div>';
            } else {
                const jRows = state.predictiveJobs.map(function (j) {
                    const title = j.model || j.serial_number || j.sku || 'Uređaj';
                    const score = Number(j.readiness_score_pct || 0);
                    const badgeCls = score >= 80 ? 'badge-success' : (score >= 40 ? 'badge-warning' : 'badge-neutral');
                    const detail = 'Keš: ' + (j.drivers_cached_hits || 0) + '/' + (j.drivers_total_hwids || 0) +
                        ' | WU: ' + (j.updates_available_count || 0) +
                        (j.os_build ? ' | ' + j.os_build : '');
                    return '<tr>' +
                        '<td data-label="Uređaj"><strong class="text-primary">' + esc(title) + '</strong></td>' +
                        '<td data-label="Spremnost"><span class="badge ' + badgeCls + ' mono">' + esc(score) + '%</span></td>' +
                        '<td data-label="Detalji" class="mono text-muted" style="font-size:0.78rem;">' + esc(detail) + '</td>' +
                    '</tr>';
                }).join('');
                jobsWrap.innerHTML =
                    '<div class="table-wrap"><table class="data-table">' +
                        '<thead><tr><th>Uređaj</th><th>Spremnost</th><th>Detalji</th></tr></thead>' +
                        '<tbody>' + jRows + '</tbody>' +
                    '</table></div>';
            }
        }
    }

    async function loadPredictive() {
        if (!document.getElementById('pw-models-wrap')) {
            renderPredictiveScaffold();
        }
        try {
            const res = await WIS.api('/api/predictive/status');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            state.predictiveKnownModels = Array.isArray(data.known_models) ? data.known_models : [];
            state.predictiveJobs = Array.isArray(data.jobs) ? data.jobs : [];
            renderPredictiveTables();
        } catch (err) {
            setPredictiveMessage('Greška pri učitavanju Predictive statusa: ' + err.message, 'danger');
        }
    }

    async function runPrewarm() {
        const mfg = (document.getElementById('pw-manufacturer')?.value || '').trim();
        const model = (document.getElementById('pw-model')?.value || '').trim();
        const serial = (document.getElementById('pw-serial')?.value || '').trim();
        const osBuild = (document.getElementById('pw-os-build')?.value || '24H2').trim();
        const btn = document.getElementById('pw-btn-prewarm');

        if (!model && !serial) {
            showToast('Unesite bar model ili serijski broj uređaja.', 'warning');
            return;
        }

        state.predictiveBusy = true;
        if (btn) btn.disabled = true;
        setPredictiveMessage('Pre-warming u toku: provera OEM BOM-a, Model DNA drajvera i Windows 11 zakrpi...', 'info');

        try {
            const res = await WIS.adminFetch('/api/predictive/prewarm', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    manufacturer: mfg,
                    model: model,
                    serial_number: serial,
                    os_build: osBuild
                })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            const score = data.readiness_score_pct !== undefined ? data.readiness_score_pct : 0;
            const summary = 'Spremnost: ' + score + '% | Model: ' + (data.model || serial || 'N/A') +
                ' | HWID Keš: ' + (data.drivers_cached_hits || 0) + '/' + (data.drivers_total_hwids || 0) +
                ' (preuzeto: ' + (data.drivers_downloaded || 0) + ')' +
                ' | Zakrpe (' + (data.os_build || osBuild) + '): ' + (data.updates_available_count || 0);
            setPredictiveMessage(summary, 'info');
            showToast('Predictive pre-warm završen (' + score + '%).', 'success');
            await loadPredictive();
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                setPredictiveMessage('Pre-warm otkazan (nedostaje admin token).', 'warning');
            } else {
                setPredictiveMessage('Greška pri pre-warm zahtevu: ' + err.message, 'danger');
                showToast('Greška: ' + err.message, 'error');
            }
        } finally {
            state.predictiveBusy = false;
            if (btn) btn.disabled = false;
        }
    }

    function switchSubTab(tab) {
        const valid = (tab === 'profiles' || tab === 'predictive') ? tab : 'pool';
        state.activeSubTab = valid;

        const bar = document.getElementById('drivers-subtabs');
        if (bar) {
            bar.querySelectorAll('[data-driver-tab]').forEach(function (btn) {
                const isActive = btn.getAttribute('data-driver-tab') === valid;
                btn.classList.toggle('active', isActive);
                btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
            });
        }

        ['pool', 'profiles', 'predictive'].forEach(function (t) {
            const pane = getSubTabEl(t);
            if (pane) pane.classList.toggle('active', t === valid);
        });

        load();
    }

    function load() {
        if (!state.initialized) {
            init();
        }
        if (state.activeSubTab === 'profiles') {
            return loadProfiles();
        }
        if (state.activeSubTab === 'predictive') {
            return loadPredictive();
        }
        return loadPool();
    }

    function init() {
        if (state.initialized) {
            return;
        }
        state.initialized = true;
        const bar = document.getElementById('drivers-subtabs');
        if (bar) {
            bar.querySelectorAll('[data-driver-tab]').forEach(function (btn) {
                btn.addEventListener('click', function () {
                    switchSubTab(btn.getAttribute('data-driver-tab'));
                });
            });
        }
        renderPoolScaffold();
        renderProfilesScaffold();
        renderPredictiveScaffold();
    }

    window.DriversUI = {
        init: init,
        load: load,
        switchSubTab: switchSubTab
    };
})(window, document);
