/* ============================================================================
 * WIS Service — Korisnici i prava pristupa (js/users.js)
 * Zero-dependency, bez emoji karaktera i bez native dijaloga.
 * ============================================================================ */

(function (window, document) {
    'use strict';

    const WIS = window.WIS;
    if (!WIS) {
        return;
    }

    const esc = WIS.escapeHtml;
    const icon = WIS.icon;
    const fmtDateTime = WIS.formatDateTime;

    const FALLBACK_PERMISSIONS = [
        { key: 'fleet', label: 'Flota & Pregled', desc: 'Flota, QR pregled, specifikacije, monitor ekrana i live logovi' },
        { key: 'records', label: 'Kartoni & Istorija', desc: 'Arhiva servisnih kartona, štampa/PDF i istorija uređaja' },
        { key: 'commands', label: 'Komande & AGY', desc: 'Daljinske komande na mašinama, masovne akcije i servisne beleške' },
        { key: 'drivers', label: 'Drajveri & Model DNA', desc: 'Driver Pool, OEM katalozi, profili modela i prediktivni keš' },
        { key: 'updates', label: 'Windows 11 Zakrpe', desc: 'Keširanje, otpremanje i brisanje Windows zakrpa' },
        { key: 'wis', label: 'WIS Mediji & USB', desc: 'Master ISO, potpisani Payload i UEFI USB Builder' },
        { key: 'analytics', label: 'Analitika & Sistem', desc: 'Benchmark analitika i Live Server Vitals' },
        { key: 'users', label: 'Korisnici & Prava', desc: 'Dodavanje, izmena, deaktivacija i brisanje korisnika' }
    ];

    const PRESETS = {
        full: ['fleet', 'records', 'commands', 'drivers', 'updates', 'wis', 'analytics', 'users'],
        tech: ['fleet', 'records', 'commands', 'drivers', 'updates', 'wis'],
        viewer: ['fleet', 'records']
    };

    const state = {
        initialized: false,
        users: [],
        permissions: FALLBACK_PERMISSIONS.slice(),
        needsAuth: false,
        forbidden: false,
        editingUsername: null,
        showForm: false,
        busy: false,
        errorText: ''
    };

    function permLabelMap() {
        const map = {};
        state.permissions.forEach(function (p) { map[p.key] = p.label; });
        return map;
    }

    function getHost() {
        return document.getElementById('analytics-users-section');
    }

    function getSelectedFormPermissions(formEl) {
        const out = [];
        if (!formEl) return out;
        const boxes = formEl.querySelectorAll('input[name="perm_key"]:checked');
        for (let i = 0; i < boxes.length; i++) {
            out.push(boxes[i].value);
        }
        return out;
    }

    function setFormPermissions(formEl, permKeys) {
        if (!formEl) return;
        const wanted = new Set(permKeys || []);
        const boxes = formEl.querySelectorAll('input[name="perm_key"]');
        for (let i = 0; i < boxes.length; i++) {
            if (!boxes[i].disabled) {
                boxes[i].checked = wanted.has(boxes[i].value);
            }
        }
    }

    function renderFormHtml() {
        if (!state.showForm) return '';
        const editing = state.editingUsername
            ? state.users.find(function (u) { return u.username === state.editingUsername; })
            : null;
        const isEdit = Boolean(editing);
        const isSa = Boolean(editing && editing.is_superadmin);
        const selectedSet = new Set(editing ? (editing.permissions || []) : PRESETS.tech);

        const permBoxes = state.permissions.map(function (p) {
            const checked = isSa || selectedSet.has(p.key);
            const dis = isSa ? ' disabled' : '';
            return '<label class="perm-card">' +
                '<input type="checkbox" name="perm_key" value="' + esc(p.key) + '"' + (checked ? ' checked' : '') + dis + '>' +
                '<span class="perm-card-copy">' +
                    '<strong>' + esc(p.label) + '</strong>' +
                    '<span class="text-muted">' + esc(p.desc) + '</span>' +
                '</span>' +
            '</label>';
        }).join('');

        return '<form id="users-editor-form" class="users-editor-form">' +
            '<div class="users-editor-head">' +
                '<strong>' + (isEdit ? ('Izmena korisnika: ' + esc(editing.username)) : 'Novi korisnik') + '</strong>' +
                '<button type="button" class="btn btn-ghost btn-sm" id="users-form-cancel-top">' + icon('close', 14) + '<span>Zatvori</span></button>' +
            '</div>' +
            '<div class="grid-3">' +
                '<div class="form-group">' +
                    '<label class="form-label" for="uf-username">Korisničko ime *</label>' +
                    '<input type="text" id="uf-username" class="input mono" required ' +
                        (isEdit ? 'disabled ' : '') +
                        'value="' + esc(editing ? editing.username : '') + '" placeholder="npr. marko">' +
                '</div>' +
                '<div class="form-group">' +
                    '<label class="form-label" for="uf-display-name">Prikazno ime</label>' +
                    '<input type="text" id="uf-display-name" class="input" ' +
                        'value="' + esc(editing ? editing.display_name : '') + '" placeholder="npr. Marko Petrović">' +
                '</div>' +
                '<div class="form-group">' +
                    '<label class="form-label" for="uf-password">' + (isEdit ? 'Nova lozinka (opciono)' : 'Lozinka (min 6) *') + '</label>' +
                    '<input type="password" id="uf-password" class="input" ' + (isEdit ? '' : 'required ') +
                        'autocomplete="new-password" placeholder="' + (isEdit ? 'Ostavi prazno za staru' : 'Unesite lozinku') + '">' +
                '</div>' +
            '</div>' +
            (isSa
                ? '<div class="callout callout-info" style="margin-top:4px;">' + icon('shield', 15) + '<span>Glavni admin nalog uvek zadržava sva prava pristupa i ne može biti deaktiviran.</span></div>'
                : '<div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">' +
                    '<span class="form-label" style="margin:0;">Prava pristupa po delovima sistema</span>' +
                    '<div class="perm-preset-row">' +
                        '<button type="button" class="btn btn-secondary btn-sm" data-perm-preset="full">Puni Admin</button>' +
                        '<button type="button" class="btn btn-secondary btn-sm" data-perm-preset="tech">Serviser</button>' +
                        '<button type="button" class="btn btn-secondary btn-sm" data-perm-preset="viewer">Pregled / Prodaja</button>' +
                    '</div>' +
                  '</div>') +
            '<div class="perm-grid">' + permBoxes + '</div>' +
            '<div style="display:flex; justify-content:flex-end; gap:8px; flex-wrap:wrap;">' +
                '<button type="button" class="btn btn-secondary btn-sm" id="users-form-cancel-btn">Otkaži</button>' +
                '<button type="submit" class="btn btn-primary btn-sm" id="users-form-save-btn"' + (state.busy ? ' disabled' : '') + '>' +
                    icon('check', 14) +
                    '<span>' + (state.busy ? 'Čuvanje...' : (isEdit ? 'Sačuvaj izmene' : 'Kreiraj korisnika')) + '</span>' +
                '</button>' +
            '</div>' +
        '</form>';
    }

    function render() {
        const host = getHost();
        if (!host) return;

        if (state.forbidden) {
            host.innerHTML = '';
            return;
        }

        if (state.needsAuth) {
            host.innerHTML =
                '<div class="panel">' +
                    '<div class="panel-header">' +
                        '<div class="panel-title">' + icon('users', 16) + '<span>Korisnici i prava pristupa</span></div>' +
                        '<span class="badge badge-neutral">Zaštićeno</span>' +
                    '</div>' +
                    '<div class="panel-body">' +
                        '<div class="callout callout-info" style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">' +
                            '<span>Prijavite se kao glavni administrator (npr. <code>admin</code>) da biste dodavali korisnike i uređivali prava pristupa.</span>' +
                            '<button type="button" class="btn btn-primary btn-sm" id="users-open-login-btn">' + icon('lock', 14) + '<span>Prijavi se kao admin</span></button>' +
                        '</div>' +
                    '</div>' +
                '</div>';
            const loginBtn = document.getElementById('users-open-login-btn');
            if (loginBtn) {
                loginBtn.addEventListener('click', function () {
                    WIS.openAdminModal({ manual: true, reason: 'Prijavite se admin nalogom za upravljanje korisnicima.' })
                        .then(function () { load(); })
                        .catch(function () {});
                });
            }
            return;
        }

        const labels = permLabelMap();
        const curUser = WIS.state.currentUser;
        const rowsHtml = state.users.length === 0
            ? '<tr><td colspan="6" class="text-muted" style="text-align:center; padding:18px;">Nema registrovanih korisnika.</td></tr>'
            : state.users.map(function (u) {
                const statusBadge = u.disabled
                    ? '<span class="badge badge-danger">Deaktiviran</span>'
                    : '<span class="badge badge-success">Aktivan</span>';
                const permsHtml = u.is_superadmin
                    ? '<span class="badge badge-accent">Sva prava (Glavni Admin)</span>'
                    : ((u.permissions && u.permissions.length > 0)
                        ? '<div class="perm-chip-row">' + u.permissions.map(function (k) {
                            return '<span class="badge badge-neutral">' + esc(labels[k] || k) + '</span>';
                        }).join('') + '</div>'
                        : '<span class="text-muted" style="font-size:0.78rem;">Bez prava</span>');
                const isSelf = Boolean(curUser && curUser.username && curUser.username.toLowerCase() === u.username.toLowerCase());
                const actionsHtml =
                    '<div style="display:flex; gap:6px; flex-wrap:wrap; justify-content:flex-end;">' +
                        '<button type="button" class="btn btn-secondary btn-sm" data-user-edit="' + esc(u.username) + '">Izmeni</button>' +
                        (!u.is_superadmin
                            ? '<button type="button" class="btn btn-secondary btn-sm" data-user-toggle="' + esc(u.username) + '" data-next-disabled="' + (u.disabled ? '0' : '1') + '">' +
                                (u.disabled ? 'Aktiviraj' : 'Deaktiviraj') +
                              '</button>'
                            : '') +
                        (!u.is_superadmin && !isSelf
                            ? '<button type="button" class="btn btn-danger btn-sm" data-user-delete="' + esc(u.username) + '">Obriši</button>'
                            : '') +
                    '</div>';
                return '<tr>' +
                    '<td data-label="Korisnik" class="mono"><strong>' + esc(u.username) + '</strong>' + (u.is_superadmin ? ' <span class="badge badge-warning">SUPER</span>' : '') + '</td>' +
                    '<td data-label="Ime">' + esc(u.display_name || '-') + '</td>' +
                    '<td data-label="Status">' + statusBadge + '</td>' +
                    '<td data-label="Prava">' + permsHtml + '</td>' +
                    '<td data-label="Poslednja prijava" class="mono text-muted" style="font-size:0.76rem;">' + esc(u.last_login ? fmtDateTime(u.last_login) : 'Nikad') + '</td>' +
                    '<td data-label="Akcije">' + actionsHtml + '</td>' +
                '</tr>';
            }).join('');

        host.innerHTML =
            '<div class="panel">' +
                '<div class="panel-header" style="flex-wrap:wrap; gap:8px;">' +
                    '<div class="panel-title">' + icon('users', 16) + '<span>Korisnici i prava pristupa</span></div>' +
                    '<div style="display:flex; gap:8px; flex-wrap:wrap;">' +
                        '<button type="button" class="btn btn-secondary btn-sm" id="users-refresh-btn">' + icon('refresh', 14) + '<span>Osveži</span></button>' +
                        '<button type="button" class="btn btn-primary btn-sm" id="users-add-btn">' + icon('plus', 14) + '<span>Dodaj korisnika</span></button>' +
                    '</div>' +
                '</div>' +
                '<div class="panel-body" style="display:flex; flex-direction:column; gap:14px;">' +
                    (state.errorText ? '<div class="callout callout-danger">' + icon('alert', 15) + '<span>' + esc(state.errorText) + '</span></div>' : '') +
                    renderFormHtml() +
                    '<div class="table-wrap">' +
                        '<table class="data-table">' +
                            '<thead><tr><th>Korisnik</th><th>Ime</th><th>Status</th><th>Prava pristupa</th><th>Poslednja prijava</th><th style="text-align:right;">Akcije</th></tr></thead>' +
                            '<tbody>' + rowsHtml + '</tbody>' +
                        '</table>' +
                    '</div>' +
                '</div>' +
            '</div>';

        bindEvents(host);
    }

    function bindEvents(host) {
        const refreshBtn = document.getElementById('users-refresh-btn');
        if (refreshBtn) refreshBtn.addEventListener('click', load);

        const addBtn = document.getElementById('users-add-btn');
        if (addBtn) {
            addBtn.addEventListener('click', function () {
                state.errorText = '';
                state.editingUsername = null;
                state.showForm = true;
                render();
            });
        }

        const cancelTop = document.getElementById('users-form-cancel-top');
        const cancelBtn = document.getElementById('users-form-cancel-btn');
        const closeForm = function () {
            state.showForm = false;
            state.editingUsername = null;
            state.errorText = '';
            render();
        };
        if (cancelTop) cancelTop.addEventListener('click', closeForm);
        if (cancelBtn) cancelBtn.addEventListener('click', closeForm);

        const form = document.getElementById('users-editor-form');
        if (form) {
            const presetBtns = form.querySelectorAll('[data-perm-preset]');
            for (let i = 0; i < presetBtns.length; i++) {
                presetBtns[i].addEventListener('click', function () {
                    const pName = presetBtns[i].getAttribute('data-perm-preset');
                    if (PRESETS[pName]) setFormPermissions(form, PRESETS[pName]);
                });
            }
            form.addEventListener('submit', async function (ev) {
                ev.preventDefault();
                state.errorText = '';
                const isEdit = Boolean(state.editingUsername);
                const usernameVal = (document.getElementById('uf-username').value || '').trim();
                const displayVal = (document.getElementById('uf-display-name').value || '').trim();
                const passwordVal = document.getElementById('uf-password').value || '';
                const permsVal = getSelectedFormPermissions(form);

                const bodyObj = {
                    display_name: displayVal,
                    permissions: permsVal
                };
                if (!isEdit) bodyObj.username = usernameVal;
                if (passwordVal) bodyObj.password = passwordVal;

                const url = isEdit
                    ? '/api/users/' + encodeURIComponent(state.editingUsername) + '/update'
                    : '/api/users';

                state.busy = true;
                render();
                try {
                    const res = await WIS.adminFetch(url, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(bodyObj)
                    });
                    const data = await res.json().catch(function () { return {}; });
                    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
                    WIS.showToast(isEdit ? 'Korisnik je uspešno ažuriran.' : 'Novi korisnik je kreiran.', 'success');
                    state.showForm = false;
                    state.editingUsername = null;
                    await load();
                } catch (err) {
                    if (!err || err.code !== 'ADMIN_AUTH_CANCELLED') {
                        state.errorText = err.message || String(err);
                    }
                } finally {
                    state.busy = false;
                    render();
                }
            });
        }

        const editBtns = host.querySelectorAll('[data-user-edit]');
        for (let i = 0; i < editBtns.length; i++) {
            editBtns[i].addEventListener('click', function () {
                state.errorText = '';
                state.editingUsername = editBtns[i].getAttribute('data-user-edit');
                state.showForm = true;
                render();
            });
        }

        const toggleBtns = host.querySelectorAll('[data-user-toggle]');
        for (let i = 0; i < toggleBtns.length; i++) {
            toggleBtns[i].addEventListener('click', async function () {
                const uname = toggleBtns[i].getAttribute('data-user-toggle');
                const nextDis = toggleBtns[i].getAttribute('data-next-disabled') === '1';
                try {
                    const res = await WIS.adminFetch('/api/users/' + encodeURIComponent(uname) + '/update', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ disabled: nextDis })
                    });
                    const data = await res.json().catch(function () { return {}; });
                    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
                    WIS.showToast(nextDis ? ('Korisnik "' + uname + '" je deaktiviran.') : ('Korisnik "' + uname + '" je aktiviran.'), 'success');
                    await load();
                } catch (err) {
                    if (!err || err.code !== 'ADMIN_AUTH_CANCELLED') {
                        WIS.showToast('Greška: ' + (err.message || err), 'error');
                    }
                }
            });
        }

        const delBtns = host.querySelectorAll('[data-user-delete]');
        for (let i = 0; i < delBtns.length; i++) {
            delBtns[i].addEventListener('click', async function () {
                const uname = delBtns[i].getAttribute('data-user-delete');
                const ok = await WIS.confirmAction({
                    title: 'Brisanje korisnika',
                    message: 'Da li ste sigurni da želite trajno da obrišete korisnika "' + uname + '"? Njegove aktivne sesije će odmah prestati da važe.',
                    confirmLabel: 'Obriši',
                    cancelLabel: 'Otkaži',
                    variant: 'danger'
                });
                if (!ok) return;
                try {
                    const res = await WIS.adminFetch('/api/users/' + encodeURIComponent(uname) + '/delete', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({})
                    });
                    const data = await res.json().catch(function () { return {}; });
                    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
                    WIS.showToast('Korisnik "' + uname + '" je obrisan.', 'success');
                    await load();
                } catch (err) {
                    if (!err || err.code !== 'ADMIN_AUTH_CANCELLED') {
                        WIS.showToast('Greška: ' + (err.message || err), 'error');
                    }
                }
            });
        }
    }

    async function load() {
        if (!state.initialized) init();
        if (WIS.state.currentUser && typeof WIS.hasPermission === 'function' && !WIS.hasPermission('users')) {
            state.forbidden = true;
            state.needsAuth = false;
            render();
            return;
        }
        state.forbidden = false;
        state.needsAuth = false;
        state.errorText = '';
        try {
            const headers = {};
            const tok = WIS.getAdminToken ? WIS.getAdminToken() : '';
            if (tok) headers['X-ServisHub-Token'] = tok;
            const res = await WIS.api('/api/users', { headers: headers });
            if (res.status === 401) {
                state.needsAuth = true;
                render();
                return;
            }
            if (res.status === 403) {
                state.forbidden = true;
                render();
                return;
            }
            if (!res.ok) {
                const errD = await res.json().catch(function () { return {}; });
                throw new Error(errD.error || ('HTTP ' + res.status));
            }
            const data = await res.json();
            state.users = Array.isArray(data.users) ? data.users : [];
            if (Array.isArray(data.available_permissions) && data.available_permissions.length > 0) {
                state.permissions = data.available_permissions;
            }
        } catch (err) {
            state.errorText = err.message || String(err);
        }
        render();
    }

    function init() {
        if (state.initialized) return;
        state.initialized = true;
    }

    window.UsersUI = {
        init: init,
        load: load
    };
})(window, document);
