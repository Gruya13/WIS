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

    const state = {
        initialized: false,
        statusData: null,
        packages: [],
        query: '',
        kbActionMsg: '',
        kbActionTone: 'info',
        uploading: false,
        uploadPct: 0,
        uploadFileName: '',
        uploadMsg: '',
        uploadTone: 'info'
    };

    function formatSize(mbVal, bytesVal) {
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

    function renderControls() {
        const host = document.getElementById('updates-controls');
        if (!host) {
            return;
        }
        host.innerHTML =
            '<div class="grid-2" style="margin-bottom:var(--space-4);">' +
                '<div class="panel">' +
                    '<div class="panel-header">' +
                        '<div class="panel-title">' + icon('download', 16) + '<span>Ručno keširanje po KB broju</span></div>' +
                    '</div>' +
                    '<div class="panel-body" style="display:flex; flex-direction:column; gap:10px;">' +
                        '<div class="grid-2" style="gap:10px;">' +
                            '<div class="form-group">' +
                                '<label class="form-label" for="upd-kb-input">KB broj</label>' +
                                '<input type="text" id="upd-kb-input" class="input mono" placeholder="npr. KB5044284">' +
                            '</div>' +
                            '<div class="form-group">' +
                                '<label class="form-label" for="upd-os-build">OS Build</label>' +
                                '<select id="upd-os-build" class="select">' +
                                    '<option value="24H2">24H2</option>' +
                                    '<option value="25H2">25H2</option>' +
                                    '<option value="23H2">23H2</option>' +
                                '</select>' +
                            '</div>' +
                        '</div>' +
                        '<div style="display:flex; flex-wrap:wrap; gap:8px; justify-content:space-between; align-items:center;">' +
                            '<button type="button" class="btn btn-warning btn-sm" id="upd-btn-prune">' + icon('trash', 14) + '<span>Prune starih zakrpi</span></button>' +
                            '<button type="button" class="btn btn-primary" id="upd-btn-cache-kb">' + icon('download', 15) + '<span>Keširaj KB</span></button>' +
                        '</div>' +
                        '<div id="upd-kb-callout" class="callout hidden"></div>' +
                    '</div>' +
                '</div>' +
                '<div class="panel">' +
                    '<div class="panel-header">' +
                        '<div class="panel-title">' + icon('upload', 16) + '<span>Otpremanje .msu / .cab paketa</span></div>' +
                        '<button type="button" class="btn btn-secondary btn-sm" id="upd-btn-refresh">' + icon('refresh', 14) + '<span>Osveži</span></button>' +
                    '</div>' +
                    '<div class="panel-body" style="display:flex; flex-direction:column; gap:10px;">' +
                        '<div id="upd-dropzone" class="dropzone" tabindex="0" role="button" aria-label="Prevuci ili izaberi .msu ili .cab fajl">' +
                            icon('upload', 24) +
                            '<div style="font-weight:600; color:var(--text-primary);">Prevucite .msu ili .cab fajl ovde</div>' +
                            '<div class="text-muted" style="font-size:0.78rem;">ili kliknite za izbor fajla sa računara</div>' +
                            '<input type="file" id="upd-file-input" accept=".msu,.cab" class="hidden">' +
                        '</div>' +
                        '<div id="upd-upload-progress" class="hidden" style="display:flex; flex-direction:column; gap:6px;">' +
                            '<div style="display:flex; justify-content:space-between; font-size:0.78rem;">' +
                                '<span id="upd-upload-name" class="mono truncate">-</span>' +
                                '<span id="upd-upload-pct" class="mono">0%</span>' +
                            '</div>' +
                            '<div class="progress-track"><div id="upd-upload-fill" class="progress-fill" style="width:0%;"></div></div>' +
                        '</div>' +
                        '<div id="upd-upload-callout" class="callout hidden"></div>' +
                    '</div>' +
                '</div>' +
            '</div>';

        const cacheBtn = document.getElementById('upd-btn-cache-kb');
        const pruneBtn = document.getElementById('upd-btn-prune');
        const refreshBtn = document.getElementById('upd-btn-refresh');
        const dropzone = document.getElementById('upd-dropzone');
        const fileInput = document.getElementById('upd-file-input');

        if (cacheBtn) cacheBtn.addEventListener('click', cacheKbPackage);
        if (pruneBtn) pruneBtn.addEventListener('click', pruneUpdates);
        if (refreshBtn) refreshBtn.addEventListener('click', load);

        if (dropzone && fileInput) {
            dropzone.addEventListener('click', function () {
                if (!state.uploading) fileInput.click();
            });
            dropzone.addEventListener('keydown', function (ev) {
                if ((ev.key === 'Enter' || ev.key === ' ') && !state.uploading) {
                    ev.preventDefault();
                    fileInput.click();
                }
            });
            ['dragenter', 'dragover'].forEach(function (evtName) {
                dropzone.addEventListener(evtName, function (ev) {
                    ev.preventDefault();
                    ev.stopPropagation();
                    dropzone.classList.add('is-dragover');
                });
            });
            ['dragleave', 'drop'].forEach(function (evtName) {
                dropzone.addEventListener(evtName, function (ev) {
                    ev.preventDefault();
                    ev.stopPropagation();
                    dropzone.classList.remove('is-dragover');
                });
            });
            dropzone.addEventListener('drop', function (ev) {
                const files = ev.dataTransfer && ev.dataTransfer.files;
                if (files && files.length > 0) {
                    handleSelectedFile(files[0]);
                }
            });
            fileInput.addEventListener('change', function () {
                if (fileInput.files && fileInput.files.length > 0) {
                    const f = fileInput.files[0];
                    fileInput.value = '';
                    handleSelectedFile(f);
                }
            });
        }
    }

    function setCallout(elId, msg, tone) {
        const box = document.getElementById(elId);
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

    function renderKpis() {
        const host = document.getElementById('updates-kpis');
        if (!host) return;
        const d = state.statusData;
        if (!d) {
            host.innerHTML =
                '<div class="kpi-card"><div class="skeleton" style="height:56px;"></div></div>' +
                '<div class="kpi-card"><div class="skeleton" style="height:56px;"></div></div>' +
                '<div class="kpi-card"><div class="skeleton" style="height:56px;"></div></div>' +
                '<div class="kpi-card"><div class="skeleton" style="height:56px;"></div></div>';
            return;
        }

        const available = Boolean(d.available);
        const totalPkg = d.total_packages !== undefined ? d.total_packages : 0;
        const totalSize = formatSize(d.total_size_mb, d.total_size_bytes);
        const kbList = Array.isArray(d.kb_list) ? d.kb_list : [];

        const kbChips = kbList.length === 0
            ? '<span class="text-muted" style="font-size:0.78rem;">Nema prepoznatih KB</span>'
            : kbList.map(function (kb) {
                const isSelected = (state.query || '').trim().toLowerCase() === String(kb).toLowerCase();
                return '<button type="button" class="chip' + (isSelected ? ' active' : '') + '" data-kb-chip="' + esc(kb) + '">' + esc(kb) + '</button>';
            }).join('');

        host.innerHTML =
            '<div class="kpi-card">' +
                '<div class="kpi-top"><span class="kpi-label">Status keša</span><span class="kpi-icon">' + icon(available ? 'checkCircle' : 'xCircle', 16) + '</span></div>' +
                '<div class="kpi-value ' + (available ? 'text-success' : 'text-danger') + '">' + (available ? 'Dostupno' : 'Nedostupno') + '</div>' +
                '<div class="kpi-sub mono truncate" title="' + esc(d.directory || '') + '">' + esc(d.directory || '-') + '</div>' +
            '</div>' +
            '<div class="kpi-card">' +
                '<div class="kpi-top"><span class="kpi-label">Ukupno paketa</span><span class="kpi-icon">' + icon('updates', 16) + '</span></div>' +
                '<div class="kpi-value tabular-nums">' + esc(totalPkg) + '</div>' +
                '<div class="kpi-sub">.msu i .cab paketi u kešu</div>' +
            '</div>' +
            '<div class="kpi-card">' +
                '<div class="kpi-top"><span class="kpi-label">Ukupna veličina</span><span class="kpi-icon">' + icon('harddrive', 16) + '</span></div>' +
                '<div class="kpi-value tabular-nums">' + esc(totalSize) + '</div>' +
                '<div class="kpi-sub">Zauzeće na lokalnom skladištu</div>' +
            '</div>' +
            '<div class="kpi-card">' +
                '<div class="kpi-top"><span class="kpi-label">Prepoznati KB</span><span class="kpi-icon">' + icon('shield', 16) + '</span></div>' +
                '<div class="filter-chips" style="margin-top:4px; max-height:68px; overflow:auto;">' + kbChips + '</div>' +
                '<div class="kpi-sub">' + esc(kbList.length) + ' KB — klik za filtriranje</div>' +
            '</div>';

        host.querySelectorAll('[data-kb-chip]').forEach(function (chip) {
            chip.addEventListener('click', function () {
                const kb = chip.getAttribute('data-kb-chip') || '';
                const input = document.getElementById('updates-search-input');
                const next = (state.query.trim().toLowerCase() === kb.toLowerCase()) ? '' : kb;
                state.query = next;
                if (input) input.value = next;
                renderKpis();
                renderTable();
            });
        });
    }

    function renderTable() {
        const container = document.getElementById('updates-container');
        if (!container) return;

        const q = (state.query || '').trim().toLowerCase();
        const filtered = state.packages.filter(function (p) {
            if (!q) return true;
            const hay = [
                p.filename || '',
                p.kb || '',
                p.file_type || '',
                p.os_build || ''
            ].join(' ').toLowerCase();
            return hay.includes(q);
        });

        if (filtered.length === 0) {
            container.innerHTML =
                '<div class="panel"><div class="empty-state">' +
                    icon('updates', 24) +
                    '<div>' + (state.packages.length === 0 ? 'Nema pronađenih .msu / .cab paketa u skladištu.' : 'Nema paketa koji odgovaraju pretrazi.') + '</div>' +
                '</div></div>';
            return;
        }

        const rows = filtered.map(function (p) {
            const ft = String(p.file_type || '').toLowerCase();
            const typeBadge = ft === 'msu'
                ? '<span class="badge badge-accent mono">MSU</span>'
                : '<span class="badge badge-violet mono">' + esc((ft || 'CAB').toUpperCase()) + '</span>';
            const kbBadge = p.kb
                ? '<span class="badge badge-neutral mono">' + esc(p.kb) + '</span>'
                : '<span class="text-muted">-</span>';
            const sizeText = formatSize(p.size_mb, p.size_bytes);
            const modDate = p.modified_at ? fmtDateTime(p.modified_at) : '-';
            const dlUrl = '/api/updates/download?filename=' + encodeURIComponent(p.filename || '');

            return '<tr>' +
                '<td data-label="Tip">' + typeBadge + '</td>' +
                '<td data-label="KB Broj">' + kbBadge + '</td>' +
                '<td data-label="Naziv datoteke" class="mono" title="' + esc(p.path || '') + '"><strong class="text-primary">' + esc(p.filename || '-') + '</strong></td>' +
                '<td data-label="Veličina" class="tabular-nums">' + esc(sizeText) + '</td>' +
                '<td data-label="Datum izmene" class="mono text-muted">' + esc(modDate) + '</td>' +
                '<td data-label="Preuzimanje">' +
                    '<a class="btn btn-secondary btn-sm" href="' + esc(dlUrl) + '" download>' + icon('download', 14) + '<span>Preuzmi</span></a>' +
                '</td>' +
            '</tr>';
        }).join('');

        container.innerHTML =
            '<div class="panel"><div class="panel-body" style="padding:0;"><div class="table-wrap">' +
                '<table class="data-table">' +
                    '<thead><tr>' +
                        '<th>Tip</th><th>KB broj</th><th>Naziv datoteke</th><th>Veličina</th><th>Datum izmene</th><th>Preuzimanje</th>' +
                    '</tr></thead>' +
                    '<tbody>' + rows + '</tbody>' +
                '</table>' +
            '</div></div></div>';
    }

    async function load() {
        if (!state.initialized) {
            init();
        }
        try {
            const res = await WIS.api('/api/updates/status');
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            state.statusData = data || {};
            state.packages = Array.isArray(data.packages) ? data.packages : [];
            renderKpis();
            renderTable();
        } catch (err) {
            const container = document.getElementById('updates-container');
            if (container) {
                container.innerHTML = '<div class="callout callout-danger">' + icon('xCircle', 16) + '<span>Greška pri očitavanju statusa zakrpi: ' + esc(err.message) + '</span></div>';
            }
        }
    }

    async function cacheKbPackage() {
        const kbInput = document.getElementById('upd-kb-input');
        const osSelect = document.getElementById('upd-os-build');
        const btn = document.getElementById('upd-btn-cache-kb');
        const kb = kbInput ? String(kbInput.value || '').trim().toUpperCase() : '';
        const osBuild = osSelect ? String(osSelect.value || '24H2').trim() : '24H2';

        if (!kb) {
            showToast('Unesite KB broj (npr. KB5044284).', 'warning');
            if (kbInput) kbInput.focus();
            return;
        }

        if (btn) btn.disabled = true;
        setCallout('upd-kb-callout', 'Preuzimanje i keširanje ' + kb + ' (' + osBuild + ') iz Microsoft Update Catalog-a...', 'info');
        try {
            const res = await WIS.adminFetch('/api/updates/cache-kb', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ kb: kb, os_build: osBuild })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) {
                throw new Error(data.error || data.message || ('HTTP ' + res.status));
            }
            const pkgName = (data.package && data.package.filename) ? data.package.filename : (data.filename || kb);
            const msg = data.message || ('Zakrpa uspešno keširana: ' + pkgName);
            setCallout('upd-kb-callout', msg, 'info');
            showToast('Zakrpa ' + kb + ' keširana.', 'success');
            if (kbInput) kbInput.value = '';
            await load();
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                setCallout('upd-kb-callout', 'Keširanje otkazano (nedostaje admin token).', 'warning');
            } else {
                setCallout('upd-kb-callout', 'Greška: ' + err.message, 'danger');
                showToast('Greška pri keširanju ' + kb + ': ' + err.message, 'error');
            }
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function pruneUpdates() {
        const confirmed = await WIS.confirmAction({
            title: 'Prune starih zakrpi',
            message: 'Da li želite da uklonite suvišne stare .msu/.cab zakrpe i zaostale privremene fajlove iz keša?',
            confirmLabel: 'Očisti keš',
            cancelLabel: 'Otkaži',
            variant: 'warning'
        });
        if (!confirmed) {
            return;
        }

        const btn = document.getElementById('upd-btn-prune');
        if (btn) btn.disabled = true;
        setCallout('upd-kb-callout', 'Čišćenje starih zakrpi u toku...', 'info');
        try {
            const res = await WIS.adminFetch('/api/updates/prune', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({})
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            const freed = data.freed_mb !== undefined ? data.freed_mb + ' MB' : fmtBytes(data.freed_bytes || 0);
            const removed = data.removed_count !== undefined ? data.removed_count : (data.removed_packages || 0);
            const msg = 'Očišćeno ' + removed + ' stavki, oslobođeno ' + freed + '.';
            setCallout('upd-kb-callout', msg, 'info');
            showToast(msg, 'success');
            await load();
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                setCallout('upd-kb-callout', 'Čišćenje otkazano (nedostaje admin token).', 'warning');
            } else {
                setCallout('upd-kb-callout', 'Greška pri čišćenju: ' + err.message, 'danger');
                showToast('Greška: ' + err.message, 'error');
            }
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    function updateUploadProgress(pct, name, barTone) {
        const box = document.getElementById('upd-upload-progress');
        const nameEl = document.getElementById('upd-upload-name');
        const pctEl = document.getElementById('upd-upload-pct');
        const fill = document.getElementById('upd-upload-fill');
        if (!box) return;
        box.classList.remove('hidden');
        if (nameEl && name) nameEl.textContent = name;
        if (pctEl) pctEl.textContent = Math.max(0, Math.min(100, Math.round(pct))) + '%';
        if (fill) {
            fill.style.width = Math.max(0, Math.min(100, pct)) + '%';
            fill.className = 'progress-fill' + (barTone ? ' ' + barTone : '');
        }
    }

    function handleSelectedFile(file) {
        if (!file || !file.name) return;
        const lower = file.name.toLowerCase();
        if (!lower.endsWith('.msu') && !lower.endsWith('.cab')) {
            showToast('Dozvoljeni su samo .msu i .cab fajlovi.', 'warning');
            setCallout('upd-upload-callout', 'Nepodržan format fajla. Izaberite .msu ili .cab paket.', 'warning');
            return;
        }
        const osSelect = document.getElementById('upd-os-build');
        const osBuild = osSelect ? String(osSelect.value || '24H2').trim() : '24H2';
        uploadUpdateFile(file, osBuild, false);
    }

    function uploadUpdateFile(file, osBuild, isRetry) {
        state.uploading = true;
        setCallout('upd-upload-callout', '', 'info');
        updateUploadProgress(0, file.name, '');

        const url = '/api/updates/upload?filename=' + encodeURIComponent(file.name) +
            '&os_build=' + encodeURIComponent(osBuild);
        const xhr = new XMLHttpRequest();
        xhr.open('POST', url, true);
        xhr.setRequestHeader('Content-Type', 'application/octet-stream');
        const tok = WIS.getAdminToken ? WIS.getAdminToken() : '';
        if (tok) {
            xhr.setRequestHeader('X-ServisHub-Token', tok);
        }

        xhr.upload.onprogress = function (ev) {
            if (ev.lengthComputable && ev.total > 0) {
                const pct = (ev.loaded / ev.total) * 100;
                updateUploadProgress(pct, file.name, '');
            }
        };

        xhr.onload = function () {
            let parsed = {};
            try {
                parsed = JSON.parse(xhr.responseText || '{}');
            } catch (e) {}

            if (xhr.status === 401 && !isRetry && WIS.openAdminModal) {
                if (WIS.setAdminToken) WIS.setAdminToken('');
                if (WIS.updateAdminSessionUI) WIS.updateAdminSessionUI();
                state.uploading = false;
                setCallout('upd-upload-callout', 'Potrebna je admin autentifikacija za otpremanje paketa.', 'warning');
                WIS.openAdminModal({ reason: 'Unesite admin token za otpremanje zakrpe.' })
                    .then(function (newTok) {
                        if (newTok) {
                            uploadUpdateFile(file, osBuild, true);
                        }
                    })
                    .catch(function () {
                        updateUploadProgress(0, file.name, 'is-warning');
                        setCallout('upd-upload-callout', 'Otpremanje otkazano (admin token nije unet).', 'warning');
                    });
                return;
            }

            state.uploading = false;
            if (xhr.status >= 200 && xhr.status < 300) {
                updateUploadProgress(100, file.name, 'is-success');
                const savedName = (parsed.package && parsed.package.filename) ? parsed.package.filename : file.name;
                setCallout('upd-upload-callout', 'Paket uspešno otpremljen: ' + savedName, 'info');
                showToast('Otpremljen paket: ' + savedName, 'success');
                load();
            } else {
                updateUploadProgress(100, file.name, 'is-danger');
                const errMsg = parsed.error || ('HTTP ' + xhr.status);
                setCallout('upd-upload-callout', 'Greška pri otpremanju: ' + errMsg, 'danger');
                showToast('Greška pri otpremanju: ' + errMsg, 'error');
            }
        };

        xhr.onerror = function () {
            state.uploading = false;
            updateUploadProgress(0, file.name, 'is-danger');
            setCallout('upd-upload-callout', 'Mrežna greška pri otpremanju fajla.', 'danger');
            showToast('Mrežna greška pri otpremanju.', 'error');
        };

        xhr.send(file);
    }

    function init() {
        if (state.initialized) {
            return;
        }
        state.initialized = true;
        renderControls();
        const searchInput = document.getElementById('updates-search-input');
        if (searchInput) {
            searchInput.addEventListener('input', function () {
                state.query = searchInput.value || '';
                renderKpis();
                renderTable();
            });
        }
    }

    window.UpdatesUI = {
        init: init,
        load: load
    };
})(window, document);
