(function (window, document) {
    'use strict';

    const WIS = window.WIS;
    if (!WIS) {
        return;
    }

    const SECTION_META = {
        fleet: {
            title: 'Flota',
            sub: 'Aktivne radne stanice, telemetrija i brzi nadzor servisa',
            searchId: 'fleet-search-input'
        },
        records: {
            title: 'Kartoni',
            sub: 'Arhiva servisnih kartona, dijagnostike i handover statusa',
            searchId: 'records-search-input'
        },
        drivers: {
            title: 'Drajveri',
            sub: 'Jedinstveni Driver Pool, Model DNA profili i prediktivni keš',
            searchId: 'dp-manifest-search'
        },
        updates: {
            title: 'Zakrpe',
            sub: 'Windows 11 offline keš, KB preuzimanje i održavanje paketa',
            searchId: 'updates-search-input'
        },
        wis: {
            title: 'WIS Mediji',
            sub: 'Master ISO slika, potpisani Payload i bezbedni UEFI USB Builder',
            searchId: ''
        },
        analytics: {
            title: 'Analitika',
            sub: 'Benchmark performanse instalacija i živi status servera',
            searchId: ''
        }
    };

    const SECTION_ORDER = ['fleet', 'records', 'drivers', 'updates', 'wis', 'analytics'];

    let pendingDeepLink = null;
    let pendingResolveDevice = '';
    let fleetTickCount = 0;
    let appInitialized = false;

    function normalizeSection(id) {
        const key = String(id || '').trim().toLowerCase();
        if (SECTION_META[key]) return key;
        if (key === 'media' || key === 'iso' || key === 'usb') return 'wis';
        if (key === 'history' || key === 'archive' || key === 'kartoni') return 'records';
        if (key === 'stats' || key === 'benchmark' || key === 'system') return 'analytics';
        if (key === 'driver-pool' || key === 'profiles') return 'drivers';
        return 'fleet';
    }

    function callSectionLoader(sec) {
        if (sec === 'fleet' && window.FleetUI && typeof window.FleetUI.load === 'function') {
            return window.FleetUI.load();
        }
        if (sec === 'records' && window.RecordsUI && typeof window.RecordsUI.load === 'function') {
            return window.RecordsUI.load();
        }
        if (sec === 'drivers' && window.DriversUI && typeof window.DriversUI.load === 'function') {
            return window.DriversUI.load();
        }
        if (sec === 'updates' && window.UpdatesUI && typeof window.UpdatesUI.load === 'function') {
            return window.UpdatesUI.load();
        }
        if (sec === 'wis' && window.WisMediaUI && typeof window.WisMediaUI.load === 'function') {
            return window.WisMediaUI.load();
        }
        if (sec === 'analytics' && window.AnalyticsUI && typeof window.AnalyticsUI.load === 'function') {
            return window.AnalyticsUI.load();
        }
        return Promise.resolve();
    }

    function canAccessSection(sec) {
        if (!WIS.state.currentUser || typeof WIS.hasPermission !== 'function') return true;
        if (sec === 'analytics') {
            return WIS.hasPermission('analytics') || WIS.hasPermission('users');
        }
        return WIS.hasPermission(sec);
    }

    function firstAllowedSection() {
        for (let i = 0; i < SECTION_ORDER.length; i++) {
            if (canAccessSection(SECTION_ORDER[i])) return SECTION_ORDER[i];
        }
        return 'fleet';
    }

    function applyUserPermissionsToNav() {
        document.querySelectorAll('[data-nav-section]').forEach(function (el) {
            const s = el.getAttribute('data-nav-section');
            el.style.display = canAccessSection(s) ? '' : 'none';
        });
        const cur = WIS.state.activeSection || 'fleet';
        if (!canAccessSection(cur)) {
            const fallback = firstAllowedSection();
            if (fallback !== cur) switchSection(fallback);
        }
        if (window.CockpitUI && typeof window.CockpitUI.isOpen === 'function' && window.CockpitUI.isOpen()) {
            if (typeof window.CockpitUI.refreshLive === 'function') window.CockpitUI.refreshLive();
        }
    }

    function switchSection(secId) {
        let sec = normalizeSection(secId);
        if (!canAccessSection(sec)) {
            const fallback = firstAllowedSection();
            if (fallback !== sec) {
                if (typeof WIS.showToast === 'function') {
                    WIS.showToast('Nemate pravo pristupa ovoj sekciji.', 'warning', 2400);
                }
                sec = fallback;
            }
        }
        WIS.state.activeSection = sec;

        document.querySelectorAll('[data-nav-section]').forEach(function (el) {
            el.classList.toggle('active', el.getAttribute('data-nav-section') === sec);
        });

        SECTION_ORDER.forEach(function (s) {
            const pane = document.getElementById('sec-' + s);
            if (pane) pane.classList.toggle('active', s === sec);
        });

        const meta = SECTION_META[sec];
        const titleEl = document.getElementById('topbar-section-title');
        const subEl = document.getElementById('topbar-section-sub');
        if (titleEl) titleEl.textContent = meta.title;
        if (subEl) subEl.textContent = meta.sub;

        return callSectionLoader(sec);
    }

    function parseDeepLink() {
        const info = { device: '', tab: '', openCard: false };
        try {
            const qs = new URLSearchParams(window.location.search || '');
            const dev = (qs.get('device') || qs.get('serial') || '').trim();
            const tab = (qs.get('tab') || '').trim().toLowerCase();
            const view = (qs.get('view') || '').trim().toLowerCase();
            if (dev) info.device = dev;
            if (tab) info.tab = tab;
            if (view === 'card' || view === 'karton' || view === 'report') info.openCard = true;
        } catch (e) {}

        try {
            const rawHash = String(window.location.hash || '').replace(/^#/, '');
            if (rawHash) {
                if (rawHash.includes('=')) {
                    const hs = new URLSearchParams(rawHash);
                    if (!info.device && (hs.get('device') || hs.get('karton'))) {
                        info.device = (hs.get('device') || hs.get('karton') || '').trim();
                        if (hs.get('karton')) info.openCard = true;
                    }
                    if (!info.tab && hs.get('tab')) {
                        info.tab = (hs.get('tab') || '').trim().toLowerCase();
                    }
                } else if (SECTION_META[rawHash.toLowerCase()]) {
                    info.section = rawHash.toLowerCase();
                }
            }
        } catch (e) {}

        if (info.device || info.openCard) {
            return info;
        }
        if (info.section) {
            return { section: info.section };
        }
        return null;
    }

    function matchDeviceKey(devices, target) {
        if (!target || !devices) return null;
        const lower = target.toLowerCase();
        const suffixMatch = lower.match(/^tk-(?:laptop|desktop|mini-?pc|server|workstation)-([a-z0-9]+)$/);
        const suffixSn = suffixMatch ? suffixMatch[1] : '';
        const entries = Array.isArray(devices)
            ? devices.map(function (d) { return [d && (d.device_id || d.id || d.computer_name), d]; })
            : Object.keys(devices).map(function (k) { return [k, devices[k]]; });

        for (let i = 0; i < entries.length; i++) {
            const key = entries[i][0];
            const d = entries[i][1] || {};
            const hw = d.hw || {};
            const candidates = [key, d.device_id, d.computer_name, d.device_tag, d.serial_number, hw.serial];
            if (candidates.some(function (v) {
                if (!v) return false;
                const s = String(v).trim().toLowerCase();
                return s === lower || (suffixSn && s === suffixSn) || s.endsWith('-' + lower);
            })) {
                return key;
            }
        }
        return null;
    }

    function reconcileDeepLinkWithFleet() {
        if (!pendingResolveDevice) return;
        const devs = WIS.state.devices;
        if (!devs || Object.keys(devs).length === 0) return;
        const matched = matchDeviceKey(devs, pendingResolveDevice);
        pendingResolveDevice = '';
        if (matched && window.CockpitUI && typeof window.CockpitUI.syncResolvedKey === 'function') {
            window.CockpitUI.syncResolvedKey(matched);
        }
    }

    function tryConsumeDeepLink() {
        if (!pendingDeepLink) return;
        const dl = pendingDeepLink;
        if (dl.section && !dl.device) {
            pendingDeepLink = null;
            switchSection(dl.section);
            return;
        }
        if (!dl.device) {
            pendingDeepLink = null;
            return;
        }
        if (!window.CockpitUI || typeof window.CockpitUI.open !== 'function') {
            return;
        }
        // Instant otvaranje (0 ms) bez čekanja /api/devices; ključ se tiho usklađuje čim flota stigne
        const tab = dl.tab || 'overview';
        pendingResolveDevice = dl.device;
        pendingDeepLink = null;
        window.CockpitUI.open(dl.device, tab, { instant: true });
    }

    function updateSidebarPulse(isOnline, statusData) {
        const pulse = document.getElementById('sidebar-server-pulse');
        if (pulse) {
            pulse.style.background = isOnline ? 'var(--success)' : 'var(--danger)';
            pulse.style.boxShadow = isOnline ? '0 0 0 3px var(--success-soft)' : '0 0 0 3px var(--danger-soft)';
        }
        const udpEl = document.getElementById('sidebar-udp-label');
        const vitals = statusData && statusData.server_vitals;
        if (udpEl && vitals && vitals.udp_port) {
            udpEl.textContent = 'UDP ' + vitals.udp_port;
        }
    }

    async function pollServerStatus() {
        try {
            const headers = {};
            const tok = WIS.getAdminToken ? WIS.getAdminToken() : '';
            if (tok) headers['X-ServisHub-Token'] = tok;
            const res = await WIS.api('/api/status', { headers: headers });
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            WIS.state.serverStatus = data;
            if (data.version) WIS.state.version = data.version;
            WIS.state.publicUrl = (data.public_url ? String(data.public_url).trim().replace(/\/+$/, '') : '');
            if (data.server_vitals && data.server_vitals.auth_required !== undefined) {
                WIS.state.authRequired = Boolean(data.server_vitals.auth_required);
            }
            if (typeof WIS.updateLowDiskBanner === 'function') {
                WIS.updateLowDiskBanner(data);
            }
            if (typeof WIS.updateAdminSessionUI === 'function') {
                WIS.updateAdminSessionUI();
            }
            updateSidebarPulse(true, data);

            if (WIS.state.activeSection === 'analytics' && window.AnalyticsUI && typeof window.AnalyticsUI.loadVitals === 'function') {
                window.AnalyticsUI.loadVitals(data);
            }
        } catch (err) {
            updateSidebarPulse(false, null);
        }
    }

    function pollFleetTick() {
        fleetTickCount += 1;
        const isFleetActive = WIS.state.activeSection === 'fleet';
        if (isFleetActive || fleetTickCount % 3 === 0) {
            if (window.FleetUI && typeof window.FleetUI.load === 'function') {
                const maybePromise = window.FleetUI.load();
                if (maybePromise && typeof maybePromise.then === 'function') {
                    maybePromise.then(reconcileDeepLinkWithFleet, reconcileDeepLinkWithFleet);
                } else {
                    reconcileDeepLinkWithFleet();
                }
            }
        }
    }

    function isEditableTarget(el) {
        if (!el) return false;
        const tag = String(el.tagName || '').toUpperCase();
        return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable === true;
    }

    function bindKeyboardShortcuts() {
        // Capture faza za Escape osigurava redosled: fullscreen -> confirm -> admin -> cockpit drawer
        document.addEventListener('keydown', function (ev) {
            if (ev.key === 'Escape') {
                const fsModal = document.getElementById('screen-fullscreen-modal');
                const confirmModal = document.getElementById('command-confirm-modal');
                const adminModal = document.getElementById('admin-token-modal');
                const cockpit = document.getElementById('cockpit-drawer');

                if (fsModal && fsModal.classList.contains('open')) {
                    return; // core.js zatvara fullscreen modal
                }
                if (confirmModal && confirmModal.classList.contains('open')) {
                    return; // core.js zatvara confirm modal
                }
                if (adminModal && adminModal.classList.contains('open')) {
                    return; // core.js zatvara admin modal
                }
                if (cockpit && cockpit.classList.contains('open') && window.CockpitUI && typeof window.CockpitUI.close === 'function') {
                    ev.preventDefault();
                    window.CockpitUI.close();
                }
                return;
            }

            if (ev.ctrlKey || ev.metaKey || ev.altKey || isEditableTarget(ev.target)) {
                return;
            }

            if (ev.key === '/') {
                const sec = WIS.state.activeSection || 'fleet';
                const searchId = SECTION_META[sec] ? SECTION_META[sec].searchId : '';
                if (searchId) {
                    const input = document.getElementById(searchId);
                    if (input) {
                        ev.preventDefault();
                        input.focus();
                        if (typeof input.select === 'function') input.select();
                    }
                }
                return;
            }

            if (ev.key >= '1' && ev.key <= '6') {
                const idx = parseInt(ev.key, 10) - 1;
                if (SECTION_ORDER[idx]) {
                    ev.preventDefault();
                    switchSection(SECTION_ORDER[idx]);
                }
            }
        }, true);
    }

    function initApp() {
        if (appInitialized) return;
        appInitialized = true;

        if (typeof WIS.hydrateIcons === 'function') {
            WIS.hydrateIcons(document);
        }

        if (window.FleetUI && typeof window.FleetUI.init === 'function') window.FleetUI.init();
        if (window.CockpitUI && typeof window.CockpitUI.init === 'function') window.CockpitUI.init();
        if (window.RecordsUI && typeof window.RecordsUI.init === 'function') window.RecordsUI.init();
        if (window.DriversUI && typeof window.DriversUI.init === 'function') window.DriversUI.init();
        if (window.UpdatesUI && typeof window.UpdatesUI.init === 'function') window.UpdatesUI.init();
        if (window.WisMediaUI && typeof window.WisMediaUI.init === 'function') window.WisMediaUI.init();
        if (window.AnalyticsUI && typeof window.AnalyticsUI.init === 'function') window.AnalyticsUI.init();

        pendingDeepLink = parseDeepLink();
        bindKeyboardShortcuts();

        if (pendingDeepLink && pendingDeepLink.device) {
            // Otvori Cockpit Pregled odmah (0 ms) pre inicijalnog renderovanja Flote
            tryConsumeDeepLink();
            const p = switchSection('fleet');
            if (p && typeof p.then === 'function') {
                p.then(reconcileDeepLinkWithFleet, reconcileDeepLinkWithFleet);
            }
        } else if (pendingDeepLink && pendingDeepLink.section) {
            switchSection(pendingDeepLink.section);
            pendingDeepLink = null;
        } else {
            switchSection('fleet');
        }

        pollServerStatus();
        if (typeof WIS.fetchCurrentUser === 'function') {
            WIS.fetchCurrentUser().then(function () {
                applyUserPermissionsToNav();
                if (WIS.state.activeSection === 'analytics' && window.UsersUI && typeof window.UsersUI.load === 'function') {
                    window.UsersUI.load();
                }
            });
        }
        window.setInterval(pollFleetTick, 3000);
        window.setInterval(pollServerStatus, 15000);
    }

    window.applyUserPermissionsToNav = applyUserPermissionsToNav;
    window.switchSection = switchSection;
    window.switchTab = switchSection;

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initApp);
    } else {
        initApp();
    }
})(window, document);
