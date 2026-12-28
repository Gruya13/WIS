/* ============================================================================
 * WIS Service — Core Frontend Runtime (js/core.js)
 * Zero-dependency, 100% offline, bez emoji karaktera i bez native dijaloga.
 * ============================================================================ */

// WIS_STATUS_CONTRACT_START
function deviceIsCompleted(d) {
    if (d.diagnostics_status === 'THERMAL_CRITICAL' || d.deployment_status === 'NEEDS_ATTENTION' || d.status_label === 'NEEDS_ATTENTION') return false;
    return ['Zavrseno', 'Završeno', 'Servisiran (AGY)'].includes(d.status_label) ||
        ['DONE', 'READY', 'COMPLETED', 'SUCCESS'].includes(d.deployment_status || d.status);
}
function deviceLiveStatus(d) {
    const base = d.live_status || "Inicijalizacija sistema...";
    if (deviceIsCompleted(d) || d.diagnostics_status === 'THERMAL_CRITICAL') {
        const diagnostic = d.diagnostics_summary || (d.cooling_verified !== true ? 'Hlađenje nije potvrđeno; potrebna ručna provera.' : 'Hlađenje provereno prema rezultatu klijenta.');
        return base + ' | ' + diagnostic;
    }
    return base;
}
// WIS_STATUS_CONTRACT_END

(function (window, document) {
    'use strict';

    const THEME_STORAGE_KEY = 'servisHubTheme';
    const SIDEBAR_STORAGE_KEY = 'servishub_sidebar_collapsed';
    const ADMIN_TOKEN_STORAGE_KEY = 'servisHubAdminToken';

    // =========================================================================
    // Inline SVG Ikonice (stroke 1.6px, bez emoji karaktera)
    // =========================================================================
    const WIS_ICONS = {
        fleet: '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>',
        records: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/>',
        drivers: '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><line x1="9" y1="1" x2="9" y2="4"/><line x1="15" y1="1" x2="15" y2="4"/><line x1="9" y1="20" x2="9" y2="23"/><line x1="15" y1="20" x2="15" y2="23"/><line x1="20" y1="9" x2="23" y2="9"/><line x1="20" y1="14" x2="23" y2="14"/><line x1="1" y1="9" x2="4" y2="9"/><line x1="1" y1="14" x2="4" y2="14"/>',
        updates: '<path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 21h5v-5"/>',
        media: '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="3"/>',
        analytics: '<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/>',
        search: '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
        sun: '<circle cx="12" cy="12" r="4"/><line x1="12" y1="2" x2="12" y2="4"/><line x1="12" y1="20" x2="12" y2="22"/><line x1="4.93" y1="4.93" x2="6.34" y2="6.34"/><line x1="17.66" y1="17.66" x2="19.07" y2="19.07"/><line x1="2" y1="12" x2="4" y2="12"/><line x1="20" y1="12" x2="22" y2="12"/><line x1="4.93" y1="19.07" x2="6.34" y2="17.66"/><line x1="17.66" y1="6.34" x2="19.07" y2="4.93"/>',
        moon: '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
        lock: '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
        unlock: '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 9.9-1"/>',
        terminal: '<polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/>',
        play: '<polygon points="6 4 20 12 6 20 6 4"/>',
        refresh: '<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>',
        print: '<polyline points="6 9 6 2 18 2 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/>',
        download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
        fullscreen: '<polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/>',
        close: '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
        check: '<polyline points="20 6 9 17 4 12"/>',
        alert: '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
        power: '<path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/>',
        menu: '<line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="18" x2="21" y2="18"/>',
        table: '<rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="3" y1="15" x2="21" y2="15"/><line x1="9" y1="9" x2="9" y2="21"/>',
        grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/>',
        upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>',
        trash: '<polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/>',
        plus: '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
        copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
        shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
        cpu: '<rect x="5" y="5" width="14" height="14" rx="2"/><rect x="9" y="9" width="6" height="6"/><line x1="9" y1="2" x2="9" y2="5"/><line x1="15" y1="2" x2="15" y2="5"/><line x1="9" y1="19" x2="9" y2="22"/><line x1="15" y1="19" x2="15" y2="22"/>',
        harddrive: '<line x1="22" y1="12" x2="2" y2="12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" y1="16" x2="6.01" y2="16"/><line x1="10" y1="16" x2="10.01" y2="16"/>',
        clock: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
        usb: '<circle cx="10" cy="7" r="1"/><circle cx="4" cy="20" r="1"/><path d="M4.7 19.3 19 5"/><path d="m21 3-3 1 2 2Z"/><path d="M9.26 7.68 5 12l2 5"/><path d="m10 14 5 2 3.5-3.5"/><path d="m18 12 1-1 1 1-1 1Z"/>',
        layers: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
        settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.77 1.02 1.42 1.08H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
        chevronLeft: '<polyline points="15 18 9 12 15 6"/>',
        chevronRight: '<polyline points="9 18 15 12 9 6"/>',
        history: '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l4 2"/>',
        command: '<path d="M18 3a3 3 0 0 0-3 3v12a3 3 0 0 0 3 3 3 3 0 0 0 3-3 3 3 0 0 0-3-3H6a3 3 0 0 0-3 3 3 3 0 0 0 3 3 3 3 0 0 0 3-3V6a3 3 0 0 0-3-3 3 3 0 0 0-3 3 3 3 0 0 0 3 3h12a3 3 0 0 0 3-3 3 3 0 0 0-3-3z"/>',
        note: '<path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>',
        zap: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
        checkCircle: '<circle cx="12" cy="12" r="10"/><polyline points="9 12 11 14 15 10"/>',
        xCircle: '<circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/>',
        info: '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
        server: '<rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/>',
        thermometer: '<path d="M14 14.76V3.5a2.5 2.5 0 0 0-5 0v11.26a4.5 4.5 0 1 0 5 0z"/>',
        wifi: '<path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M1.42 9a16 16 0 0 1 21.16 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/>',
        activity: '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
        qrcode: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="3" height="3"/><line x1="21" y1="14" x2="21" y2="17"/><line x1="14" y1="21" x2="17" y2="21"/><line x1="21" y1="21" x2="21" y2="21"/>',
        logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/>',
        users: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>'
    };

    window.WIS_ICONS = WIS_ICONS;

    function icon(name, size) {
        const px = Number(size) > 0 ? Number(size) : 16;
        const body = WIS_ICONS[name] || WIS_ICONS.info;
        return '<svg class="wis-icon" width="' + px + '" height="' + px +
            '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" ' +
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + '</svg>';
    }

    function hydrateIcons(root) {
        const scope = root || document;
        if (!scope || !scope.querySelectorAll) return;
        const nodes = scope.querySelectorAll('[data-icon]');
        for (let i = 0; i < nodes.length; i++) {
            const el = nodes[i];
            const name = el.getAttribute('data-icon');
            const size = parseInt(el.getAttribute('data-icon-size') || '16', 10);
            if (name) {
                el.innerHTML = icon(name, size);
            }
        }
    }

    // =========================================================================
    // Zajedničko stanje aplikacije
    // =========================================================================
    const state = {
        activeSection: 'fleet',
        theme: 'dark',
        sidebarCollapsed: false,
        devices: {},
        selectedDeviceId: null,
        selectedDeviceIds: new Set(),
        cockpitOpen: false,
        cockpitTab: 'overview',
        fleetFilter: 'all',
        fleetView: 'table',
        fleetQuery: '',
        serverStatus: null,
        version: '',
        authRequired: null,
        publicUrl: '',
        currentUser: null,
        availablePermissions: [],
        isPublicProxy: false
    };

    // =========================================================================
    // Pomoćne funkcije za formatiranje i bezbednost (XSS)
    // =========================================================================
    function escapeHtml(str) {
        if (str === null || str === undefined) return '';
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#039;');
    }

    function formatBytes(bytes) {
        const num = Number(bytes);
        if (!Number.isFinite(num) || num <= 0) return '0 B';
        const k = 1024;
        const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
        const i = Math.min(sizes.length - 1, Math.floor(Math.log(num) / Math.log(k)));
        return parseFloat((num / Math.pow(k, i)).toFixed(i === 0 ? 0 : 2)) + ' ' + sizes[i];
    }

    function formatDuration(seconds) {
        const total = Math.max(0, Math.round(Number(seconds) || 0));
        if (total < 60) return total + 's';
        const h = Math.floor(total / 3600);
        const m = Math.floor((total % 3600) / 60);
        const s = total % 60;
        if (h > 0) return h + 'h ' + m + 'm';
        return s > 0 ? m + 'm ' + s + 's' : m + 'm';
    }

    function formatDateTime(input) {
        if (input === null || input === undefined || input === '') return '-';
        let d;
        if (input instanceof Date) {
            d = input;
        } else if (typeof input === 'number') {
            d = new Date(input < 1e12 ? input * 1000 : input);
        } else {
            d = new Date(String(input));
        }
        if (Number.isNaN(d.getTime())) return String(input);
        const pad = function (n) { return String(n).padStart(2, '0'); };
        return pad(d.getDate()) + '.' + pad(d.getMonth() + 1) + '.' + d.getFullYear() + ' ' +
            pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
    }

    function formatInlineMarkdown(str) {
        return str
            .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
            .replace(/\*([^*]+)\*/g, '<em>$1</em>')
            .replace(/`([^`]+)`/g, '<code class="md-code">$1</code>');
    }

    function renderMarkdown(mdText) {
        if (!mdText || !String(mdText).trim()) {
            return '<div class="text-muted" style="font-style:italic;">Dnevnik intervencija je trenutno prazan.</div>';
        }
        const lines = String(mdText).split('\n');
        const html = [];
        let inList = false;

        for (let i = 0; i < lines.length; i++) {
            const line = escapeHtml(lines[i]);
            const trimmed = line.trim();
            if (line.startsWith('### ')) {
                if (inList) { html.push('</ul>'); inList = false; }
                html.push('<h4 class="md-h3">' + formatInlineMarkdown(line.substring(4)) + '</h4>');
            } else if (line.startsWith('## ')) {
                if (inList) { html.push('</ul>'); inList = false; }
                html.push('<h3 class="md-h2">' + formatInlineMarkdown(line.substring(3)) + '</h3>');
            } else if (line.startsWith('# ')) {
                if (inList) { html.push('</ul>'); inList = false; }
                html.push('<h2 class="md-h1">' + formatInlineMarkdown(line.substring(2)) + '</h2>');
            } else if (trimmed === '---') {
                if (inList) { html.push('</ul>'); inList = false; }
                html.push('<hr class="md-hr">');
            } else if (trimmed.startsWith('- ') || trimmed.startsWith('* ')) {
                if (!inList) { html.push('<ul class="md-ul">'); inList = true; }
                html.push('<li>' + formatInlineMarkdown(trimmed.substring(2)) + '</li>');
            } else if (trimmed === '') {
                if (inList) { html.push('</ul>'); inList = false; }
                html.push('<div class="md-space"></div>');
            } else {
                if (inList) { html.push('</ul>'); inList = false; }
                html.push('<p class="md-p">' + formatInlineMarkdown(line) + '</p>');
            }
        }
        if (inList) html.push('</ul>');
        return html.join('');
    }

    async function copyText(text, label) {
        const value = text === null || text === undefined ? '' : String(text);
        if (!value) {
            showToast('Nema sadržaja za kopiranje.', 'warning');
            return false;
        }
        try {
            if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                await navigator.clipboard.writeText(value);
            } else {
                const ta = document.createElement('textarea');
                ta.value = value;
                ta.setAttribute('readonly', '');
                ta.style.position = 'fixed';
                ta.style.left = '-9999px';
                document.body.appendChild(ta);
                ta.select();
                document.execCommand('copy');
                document.body.removeChild(ta);
            }
            showToast((label ? label + ': ' : '') + 'Kopirano u privremenu memoriju.', 'success', 2400);
            return true;
        } catch (err) {
            showToast('Kopiranje nije uspelo.', 'error');
            return false;
        }
    }

    // =========================================================================
    // Toast notifikacije
    // =========================================================================
    function showToast(message, type, durationMs) {
        const container = document.getElementById('toast-container');
        if (!container) return null;
        const kind = ['success', 'error', 'warning', 'info'].includes(type) ? type : 'info';
        const iconName = kind === 'success' ? 'checkCircle'
            : kind === 'error' ? 'xCircle'
                : kind === 'warning' ? 'alert' : 'info';

        const el = document.createElement('div');
        el.className = 'toast toast-' + kind;
        el.setAttribute('role', kind === 'error' ? 'alert' : 'status');
        el.innerHTML =
            '<span class="text-' + (kind === 'error' ? 'danger' : kind === 'info' ? 'accent' : kind) + '">' +
            icon(iconName, 16) + '</span>' +
            '<div style="flex:1;min-width:0;">' + escapeHtml(message) + '</div>';
        container.appendChild(el);

        const ttl = Number(durationMs) > 0 ? Number(durationMs) : (kind === 'error' ? 5000 : 3400);
        window.setTimeout(function () {
            el.style.opacity = '0';
            el.style.transform = 'translateY(6px)';
            el.style.transition = 'opacity 180ms ease, transform 180ms ease';
            window.setTimeout(function () {
                if (el.parentNode) el.parentNode.removeChild(el);
            }, 200);
        }, ttl);
        return el;
    }

    // =========================================================================
    // Tema (Dark / Light) i Sidebar
    // =========================================================================
    function getTheme() {
        return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
    }

    function setTheme(theme) {
        const next = theme === 'light' ? 'light' : 'dark';
        state.theme = next;
        document.documentElement.setAttribute('data-theme', next);
        try {
            localStorage.setItem(THEME_STORAGE_KEY, next);
        } catch (e) {}
        const btn = document.getElementById('btn-theme-toggle');
        if (btn) {
            btn.innerHTML = icon(next === 'dark' ? 'sun' : 'moon', 16);
            btn.title = next === 'dark' ? 'Prebaci na svetlu temu' : 'Prebaci na tamnu temu';
            btn.setAttribute('aria-label', btn.title);
        }
    }

    function toggleTheme() {
        setTheme(getTheme() === 'dark' ? 'light' : 'dark');
    }

    function applySidebarState(collapsed) {
        state.sidebarCollapsed = Boolean(collapsed);
        const sidebar = document.getElementById('app-sidebar') || document.querySelector('.sidebar');
        const toggleBtn = document.getElementById('sidebar-toggle-btn');
        if (sidebar) sidebar.classList.toggle('collapsed', state.sidebarCollapsed);
        if (toggleBtn) {
            toggleBtn.innerHTML = icon(state.sidebarCollapsed ? 'chevronRight' : 'chevronLeft', 16);
        }
    }

    function toggleSidebar() {
        const next = !state.sidebarCollapsed;
        applySidebarState(next);
        try {
            localStorage.setItem(SIDEBAR_STORAGE_KEY, next ? '1' : '0');
        } catch (e) {}
    }

    // =========================================================================
    // Admin Sesija & Modal (asinhroni Promise modal tok)
    // =========================================================================
    let adminModalResolve = null;
    let adminModalReject = null;

    function getAdminToken() {
        try {
            return sessionStorage.getItem(ADMIN_TOKEN_STORAGE_KEY) || '';
        } catch (e) {
            return '';
        }
    }

    function setAdminToken(tok) {
        const value = tok ? String(tok).trim() : '';
        try {
            if (value) {
                sessionStorage.setItem(ADMIN_TOKEN_STORAGE_KEY, value);
            } else {
                sessionStorage.removeItem(ADMIN_TOKEN_STORAGE_KEY);
            }
        } catch (e) {}
        updateAdminSessionUI();
        return value;
    }

    function hasPermission(perm) {
        const u = state.currentUser;
        if (!u) return true;
        if (u.is_superadmin === true) return true;
        const p = String(perm || '').trim().toLowerCase();
        return Array.isArray(u.permissions) && u.permissions.indexOf(p) >= 0;
    }

    async function fetchCurrentUser() {
        try {
            const headers = {};
            const tok = getAdminToken();
            if (tok) headers['X-ServisHub-Token'] = tok;
            const res = await fetch('/api/auth/me', { headers: headers });
            if (!res.ok) return state.currentUser;
            const data = await res.json();
            if (data && typeof data === 'object') {
                state.isPublicProxy = Boolean(data.is_public_proxy);
                if (Array.isArray(data.available_permissions)) {
                    state.availablePermissions = data.available_permissions;
                }
                state.currentUser = (data.authenticated && data.user) ? data.user : null;
            }
        } catch (e) {}
        updateAdminSessionUI();
        return state.currentUser;
    }

    async function logoutUser() {
        try {
            await fetch('/auth/logout', {
                method: 'POST',
                headers: { 'Accept': 'application/json' }
            });
        } catch (e) {}
        state.currentUser = null;
        setAdminToken('');
        updateAdminSessionUI();
        if (state.isPublicProxy) {
            window.location.href = '/auth/login';
        } else {
            window.location.reload();
        }
    }

    function updateAdminSessionUI() {
        const tok = getAdminToken();
        const cur = state.currentUser;
        const isAuth = Boolean(tok || cur);
        const btn = document.getElementById('btn-admin-session');
        const iconEl = document.getElementById('admin-session-icon');
        const labelEl = document.getElementById('admin-session-label');
        const statusEl = document.getElementById('admin-token-status');
        const activeBox = document.getElementById('auth-user-active-box');
        const activeText = document.getElementById('auth-user-active-text');

        if (btn) {
            btn.classList.toggle('is-authenticated', isAuth);
        }
        if (iconEl) {
            iconEl.innerHTML = icon(isAuth ? 'unlock' : 'lock', 15);
        }
        if (labelEl) {
            labelEl.textContent = cur ? (cur.display_name || cur.username) : (tok ? 'Admin aktivan' : 'Prijava');
        }
        if (activeBox) {
            activeBox.style.display = cur ? 'flex' : 'none';
            if (cur && activeText) {
                activeText.textContent = 'Prijavljeni ste kao: ' + (cur.username || cur.display_name || 'korisnik') + (cur.is_superadmin ? ' (Glavni Admin)' : '');
            }
        }
        if (statusEl) {
            if (cur) {
                statusEl.className = 'badge badge-success';
                statusEl.textContent = 'Aktivna sesija: ' + (cur.username || 'korisnik');
            } else {
                statusEl.className = 'badge ' + (tok ? 'badge-success' : 'badge-neutral');
                statusEl.textContent = tok ? 'Token je aktivan u ovoj kartici' : 'Token nije podešen';
            }
        }
    }

    function settleAdminModal(accepted, tokenValue) {
        const modal = document.getElementById('admin-token-modal');
        if (modal) {
            modal.classList.remove('open');
            modal.setAttribute('aria-hidden', 'true');
        }
        const res = adminModalResolve;
        const rej = adminModalReject;
        adminModalResolve = null;
        adminModalReject = null;

        if (accepted && res) {
            res(tokenValue);
        } else if (!accepted && rej) {
            const err = new Error('Admin autorizacija je otkazana.');
            err.code = 'ADMIN_AUTH_CANCELLED';
            err.status = 401;
            rej(err);
        }
    }

    function openAdminModal(options) {
        const opts = options || {};
        const modal = document.getElementById('admin-token-modal');
        const input = document.getElementById('admin-token-input');
        const statusEl = document.getElementById('admin-token-status');
        if (!modal) {
            return Promise.reject(new Error('Admin token modal nije pronađen u DOM-u.'));
        }

        if (adminModalReject) {
            settleAdminModal(false);
        }

        updateAdminSessionUI();
        if (statusEl && opts.reason) {
            statusEl.className = 'badge badge-warning';
            statusEl.textContent = opts.reason;
        }
        if (input) {
            input.value = opts.manual ? getAdminToken() : '';
        }

        modal.classList.add('open');
        modal.setAttribute('aria-hidden', 'false');
        window.setTimeout(function () {
            if (input) {
                input.focus();
                input.select();
            }
        }, 30);

        return new Promise(function (resolve, reject) {
            adminModalResolve = resolve;
            adminModalReject = reject;
        });
    }

    function closeAdminModal(reason) {
        if (reason === 'saved') {
            settleAdminModal(true, getAdminToken());
        } else {
            settleAdminModal(false);
        }
    }

    // =========================================================================
    // Fetch wrapperi: api() i adminFetch()
    // =========================================================================
    async function api(url, options) {
        const res = await fetch(url, options || {});
        return res;
    }

    async function adminFetch(url, options) {
        const opts = Object.assign({}, options || {});
        const baseHeaders = Object.assign({}, opts.headers || {});
        const tok = getAdminToken();
        if (tok) {
            baseHeaders['X-ServisHub-Token'] = tok;
        }
        opts.headers = baseHeaders;

        let res = await fetch(url, opts);
        if (res.status === 401) {
            setAdminToken('');
            let newTok;
            try {
                newTok = await openAdminModal({
                    reason: 'Zahtev je odbijen (401). Unesite važeći Admin Token.'
                });
            } catch (cancelErr) {
                throw cancelErr;
            }
            if (!newTok) {
                const err = new Error('Admin token nije unet.');
                err.code = 'ADMIN_AUTH_CANCELLED';
                err.status = 401;
                throw err;
            }
            const retryHeaders = Object.assign({}, baseHeaders);
            if (newTok === '__COOKIE_SESSION__') {
                delete retryHeaders['X-ServisHub-Token'];
            } else {
                retryHeaders['X-ServisHub-Token'] = newTok;
            }
            res = await fetch(url, Object.assign({}, opts, { headers: retryHeaders }));
        }
        return res;
    }

    // =========================================================================
    // Confirm Modal (Promise-bazirani wrapper)
    // =========================================================================
    let confirmModalResolve = null;

    function confirmAction(optionsOrTitle, maybeMessage) {
        const opts = (typeof optionsOrTitle === 'string')
            ? { title: optionsOrTitle, message: maybeMessage || '' }
            : Object.assign({}, optionsOrTitle || {});

        const modal = document.getElementById('command-confirm-modal');
        const titleEl = document.getElementById('command-confirm-title');
        const msgEl = document.getElementById('command-confirm-message');
        const actionBtn = document.getElementById('btn-confirm-command-action');
        const cancelBtn = document.getElementById('btn-confirm-command-cancel');

        if (!modal) return Promise.resolve(false);

        if (confirmModalResolve) {
            const prev = confirmModalResolve;
            confirmModalResolve = null;
            prev(false);
        }

        const variant = opts.variant || 'warning';
        const titleText = opts.title || 'Potvrda Akcije';
        if (titleEl) {
            const titleIcon = variant === 'danger' ? 'alert' : variant === 'primary' ? 'info' : 'alert';
            titleEl.innerHTML = icon(titleIcon, 16) + '<span>' + escapeHtml(titleText) + '</span>';
        }
        if (msgEl) {
            msgEl.textContent = opts.message || 'Da li ste sigurni da želite da izvršite ovu akciju?';
        }
        if (actionBtn) {
            actionBtn.textContent = opts.confirmLabel || 'Potvrdi';
            actionBtn.className = 'btn ' + (
                variant === 'danger' ? 'btn-danger-solid'
                    : variant === 'primary' ? 'btn-primary'
                        : 'btn-warning-solid'
            );
        }
        if (cancelBtn) {
            cancelBtn.textContent = opts.cancelLabel || 'Otkaži';
        }

        modal.classList.add('open');
        modal.setAttribute('aria-hidden', 'false');
        window.setTimeout(function () {
            if (actionBtn) actionBtn.focus();
        }, 30);

        return new Promise(function (resolve) {
            confirmModalResolve = resolve;
        });
    }

    function closeConfirmModal(result) {
        const modal = document.getElementById('command-confirm-modal');
        if (modal) {
            modal.classList.remove('open');
            modal.setAttribute('aria-hidden', 'true');
        }
        if (confirmModalResolve) {
            const res = confirmModalResolve;
            confirmModalResolve = null;
            res(Boolean(result));
        }
    }

    // =========================================================================
    // Fullscreen Screen Mirror Modal
    // =========================================================================
    function openFullscreenScreen(title, src, meta) {
        const modal = document.getElementById('screen-fullscreen-modal');
        const titleEl = document.getElementById('screen-fullscreen-title');
        const imgEl = document.getElementById('screen-fullscreen-img');
        const metaEl = document.getElementById('screen-fullscreen-meta');
        if (!modal || !imgEl) return;
        if (titleEl) titleEl.innerHTML = icon('fullscreen', 16) + '<span>' + escapeHtml(title || 'Ogledalo ekrana') + '</span>';
        if (metaEl) metaEl.textContent = meta || '1 Hz Live';
        if (src) imgEl.src = src;
        modal.classList.add('open');
        modal.setAttribute('aria-hidden', 'false');
    }

    function closeFullscreenScreen() {
        const modal = document.getElementById('screen-fullscreen-modal');
        if (!modal) return;
        modal.classList.remove('open');
        modal.setAttribute('aria-hidden', 'true');
    }

    // =========================================================================
    // Kanonski Badge helperi (strogo bez lažnog zelenog i XSS-bezbedni)
    // =========================================================================
    function getAutopilotBadge(input) {
        const ap = (input && input.autopilot) ? input.autopilot : (input || {});
        const apStatus = ap.status || (input && input.hw && input.hw.autopilot_status) || '';
        const apVerdict = String(ap.binary_verdict || '').toUpperCase();
        const apTenant = ap.tenant_domain || ap.tenant || ap.assigned_device_name || '';

        if (ap.is_locked === true || apVerdict === 'IMA_AUTOPILOT' || apStatus === 'Autopilot') {
            const detail = apTenant ? ' (' + escapeHtml(apTenant) + ')' : ' (Zaključan)';
            return '<span class="badge badge-danger">' + icon('shield', 12) + 'IMA AUTOPILOT' + detail + '</span>';
        }
        if (apVerdict === 'NEMA_AUTOPILOT' && ap.confirmed_free === true) {
            return '<span class="badge badge-success">' + icon('check', 12) + 'NEMA AUTOPILOT</span>';
        }
        if (apStatus === 'Clean' && ap.confirmed_free === true) {
            return '<span class="badge badge-success">' + icon('check', 12) + 'NEMA AUTOPILOT</span>';
        }
        if (apVerdict === 'NIJE_PROVERENO' || ap.matrix_code) {
            const code = ap.matrix_code ? ' (' + escapeHtml(ap.matrix_code) + ')' : '';
            return '<span class="badge badge-warning">' + icon('alert', 12) + 'NIJE PROVERENO' + code + '</span>';
        }
        if (apStatus === 'AadMdm') {
            return '<span class="badge badge-warning">' + icon('alert', 12) + 'AAD/MDM</span>';
        }
        return '<span class="badge badge-neutral">' + icon('shield', 12) + 'Autopilot N/A</span>';
    }

    function getSmartBadge(input) {
        const smart = (input && (input.smart || (input.tab_data && input.tab_data.smart))) ||
            (input && (input.Category !== undefined || input.category !== undefined || input.ssd_health !== undefined || input.SsdHealth !== undefined) ? input : null);
        if (!smart) return '';
        const cat = String(smart.Category || smart.category || 'OK').toUpperCase();
        const rawPct = (smart.SsdHealth !== undefined && smart.SsdHealth !== null) ? smart.SsdHealth : smart.ssd_health;
        const pctLabel = (rawPct !== undefined && rawPct !== null && rawPct !== '') ? ' ' + escapeHtml(rawPct) + '%' : '';

        if (cat === 'CRITICAL') {
            return '<span class="badge badge-danger">' + icon('harddrive', 12) + 'SMART: KRITIČNO' + pctLabel + '</span>';
        }
        if (cat === 'WARNING') {
            return '<span class="badge badge-warning">' + icon('harddrive', 12) + 'SMART:' + (pctLabel || ' UPOZORENJE') + '</span>';
        }
        return '<span class="badge badge-success">' + icon('harddrive', 12) + 'SMART:' + (pctLabel || ' OK') + '</span>';
    }

    function getWarrantyBadge(input) {
        const w = (input && (input.warranty || (input.oem && input.oem.warranty) || (input.tab_data && input.tab_data.warranty) || (input.latest_report && input.latest_report.warranty))) ||
            (input && (input.in_warranty !== undefined || input.days_remaining !== undefined || input.service_level !== undefined) ? input : null);
        if (!w) return '';
        const inWarr = Boolean(w.in_warranty || (Number(w.days_remaining) > 0) || (w.status_label && String(w.status_label).toLowerCase().includes('u garanciji')));
        const days = w.days_remaining;
        const sLevel = String(w.service_level || '').toLowerCase();
        const isPremier = sLevel.includes('premier') || sLevel.includes('onsite');

        if (inWarr) {
            let text = isPremier ? 'Premier Onsite' : 'U Garanciji';
            if (days !== undefined && days !== null && Number(days) > 0) {
                text += ' (' + escapeHtml(days) + 'd)';
            }
            return '<span class="badge badge-success">' + icon('shield', 12) + text + '</span>';
        }
        return '<span class="badge badge-danger">' + icon('shield', 12) + 'Van Garancije</span>';
    }

    function getHandoverBadge(statusOrDevice) {
        const raw = (statusOrDevice && typeof statusOrDevice === 'object')
            ? (statusOrDevice.handover_status || statusOrDevice.deployment_status || statusOrDevice.status_label || '')
            : (statusOrDevice || '');
        const s = String(raw).toUpperCase().trim();
        if (s === 'READY' || s === 'SPREMNO' || s === 'PASS' || s === 'DONE' || s === 'COMPLETED' || s === 'ZAVRSENO' || s === 'ZAVRŠENO') {
            return '<span class="badge badge-success">' + icon('check', 12) + 'Spremno</span>';
        }
        if (s === 'FAIL' || s === 'KVAR' || s === 'BLOCKED' || s === 'CRITICAL' || s === 'THERMAL_CRITICAL' || s === 'AUTOPILOT_LOCKED' || s === 'KVAR (AGY)') {
            return '<span class="badge badge-danger">' + icon('xCircle', 12) + 'Kvar / Blokada</span>';
        }
        if (s === 'WARNING' || s === 'WARN' || s === 'NEEDS_ATTENTION' || s === 'MANUAL_CHECK' || s === 'UPOZORENJE') {
            return '<span class="badge badge-warning">' + icon('alert', 12) + 'Pažnja</span>';
        }
        if (s === 'ACTIVE' || s === 'AKTIVNO' || s === 'RUNNING' || s === 'RESTART U TOKU') {
            return '<span class="badge badge-accent">' + icon('activity', 12) + 'U toku</span>';
        }
        return '<span class="badge badge-neutral">' + escapeHtml(raw || 'N/A') + '</span>';
    }

    // =========================================================================
    // 6-Fazni Phase Stepper
    // =========================================================================
    const PHASE_LABELS = ['WinPE', 'DISM', 'OOBE', 'Drajveri', 'Zakrpe', 'Predaja'];

    function renderPhaseStepper(phase, options) {
        const opts = options || {};
        const current = Math.max(1, Math.min(6, Number(phase) || 1));
        const completed = Boolean(opts.completed);
        const warning = Boolean(opts.warning);
        const error = Boolean(opts.error);
        const labels = Array.isArray(opts.labels) && opts.labels.length === 6 ? opts.labels : PHASE_LABELS;

        let html = '<div class="phase-stepper" role="progressbar" aria-valuemin="1" aria-valuemax="6" aria-valuenow="' + current + '">';
        for (let i = 1; i <= 6; i++) {
            let cls = '';
            if (completed) {
                cls = (i === 6 && error) ? 'is-error' : (i === 6 && warning) ? 'is-warning' : 'is-done';
            } else if (i < current) {
                cls = 'is-done';
            } else if (i === current) {
                cls = error ? 'is-error' : warning ? 'is-warning' : 'is-active';
            }
            html += '<div class="phase-step ' + cls + '" title="Faza ' + i + ': ' + escapeHtml(labels[i - 1]) + '">' +
                '<div class="phase-step-bar"></div>' +
                '<span class="phase-step-label">' + i + '. ' + escapeHtml(labels[i - 1]) + '</span>' +
                '</div>';
        }
        html += '</div>';
        return html;
    }

    // =========================================================================
    // Zero-Dependency QR Code SVG Generator (ISO/IEC 18004, Byte mode, ECC-M)
    // =========================================================================
    const QR_GF_EXP = new Array(512);
    const QR_GF_LOG = new Array(256);
    (function initQrGalois() {
        let x = 1;
        for (let i = 0; i < 255; i++) {
            QR_GF_EXP[i] = x;
            QR_GF_LOG[x] = i;
            x <<= 1;
            if (x & 0x100) x ^= 0x11d;
        }
        for (let i = 255; i < 512; i++) QR_GF_EXP[i] = QR_GF_EXP[i - 255];
    })();

    function qrGfMul(a, b) {
        if (a === 0 || b === 0) return 0;
        return QR_GF_EXP[QR_GF_LOG[a] + QR_GF_LOG[b]];
    }

    function qrRsGenPoly(ecLen) {
        let p = [1];
        for (let i = 0; i < ecLen; i++) {
            const np = new Array(p.length + 1).fill(0);
            const f = QR_GF_EXP[i];
            for (let j = 0; j < p.length; j++) {
                np[j] ^= p[j];
                np[j + 1] ^= qrGfMul(p[j], f);
            }
            p = np;
        }
        return p;
    }

    function qrRsEncode(data, ecLen) {
        const gen = qrRsGenPoly(ecLen);
        const res = new Array(ecLen).fill(0);
        for (let i = 0; i < data.length; i++) {
            const coef = data[i] ^ res[0];
            res.shift();
            res.push(0);
            if (coef !== 0) {
                for (let j = 0; j < ecLen; j++) {
                    res[j] ^= qrGfMul(gen[j + 1], coef);
                }
            }
        }
        return res;
    }

    // ECC Level M block specs for Versions 1..10: [ecPerBlock, g1Blocks, g1Data, g2Blocks, g2Data, alignCoords]
    const QR_M_SPECS = [
        null,
        [10, 1, 16, 0, 0, []],
        [16, 1, 28, 0, 0, [6, 18]],
        [26, 1, 44, 0, 0, [6, 22]],
        [18, 2, 32, 0, 0, [6, 26]],
        [24, 2, 43, 0, 0, [6, 30]],
        [16, 4, 27, 0, 0, [6, 34]],
        [18, 4, 31, 0, 0, [6, 22, 38]],
        [22, 2, 38, 2, 39, [6, 24, 42]],
        [22, 3, 36, 2, 37, [6, 26, 46]],
        [26, 4, 43, 1, 44, [6, 28, 50]]
    ];

    function qrUtf8Bytes(str) {
        const s = String(str || '');
        if (typeof TextEncoder !== 'undefined') {
            return Array.from(new TextEncoder().encode(s));
        }
        const enc = unescape(encodeURIComponent(s));
        const out = new Array(enc.length);
        for (let i = 0; i < enc.length; i++) out[i] = enc.charCodeAt(i);
        return out;
    }

    function qrBchDigit(val) {
        let d = 0;
        while (val !== 0) { d++; val >>>= 1; }
        return d;
    }

    function qrFormatBits(mask) {
        // ECC M = 00
        const data = (0 << 3) | mask;
        let d = data << 10;
        while (qrBchDigit(d) - qrBchDigit(0x537) >= 0) {
            d ^= (0x537 << (qrBchDigit(d) - qrBchDigit(0x537)));
        }
        return ((data << 10) | d) ^ 0x5412;
    }

    function qrVersionBits(ver) {
        let d = ver << 12;
        while (qrBchDigit(d) - qrBchDigit(0x1f25) >= 0) {
            d ^= (0x1f25 << (qrBchDigit(d) - qrBchDigit(0x1f25)));
        }
        return (ver << 12) | d;
    }

    function buildQrMatrix(text) {
        const bytes = qrUtf8Bytes(text);
        let ver = 0;
        for (let v = 1; v < QR_M_SPECS.length; v++) {
            const sp = QR_M_SPECS[v];
            const totalDataBytes = sp[1] * sp[2] + sp[3] * sp[4];
            const countBits = v <= 9 ? 8 : 16;
            const totalBits = 4 + countBits + bytes.length * 8;
            if (totalBits <= totalDataBytes * 8) {
                ver = v;
                break;
            }
        }
        if (ver === 0) return null;

        const sp = QR_M_SPECS[ver];
        const ecLen = sp[0];
        const g1b = sp[1], g1d = sp[2], g2b = sp[3], g2d = sp[4];
        const align = sp[5];
        const totalDataBytes = g1b * g1d + g2b * g2d;

        const bits = [];
        function pushBits(val, len) {
            for (let i = len - 1; i >= 0; i--) bits.push((val >>> i) & 1);
        }
        pushBits(0b0100, 4);
        pushBits(bytes.length, ver <= 9 ? 8 : 16);
        for (let i = 0; i < bytes.length; i++) pushBits(bytes[i], 8);
        const maxBits = totalDataBytes * 8;
        const term = Math.min(4, maxBits - bits.length);
        pushBits(0, term);
        while (bits.length % 8 !== 0) bits.push(0);
        const dataCw = [];
        for (let i = 0; i < bits.length; i += 8) {
            let b = 0;
            for (let j = 0; j < 8; j++) b = (b << 1) | bits[i + j];
            dataCw.push(b);
        }
        const pads = [0xec, 0x11];
        let pi = 0;
        while (dataCw.length < totalDataBytes) {
            dataCw.push(pads[pi % 2]);
            pi++;
        }

        const dataBlocks = [];
        const ecBlocks = [];
        let off = 0;
        for (let b = 0; b < g1b; b++) {
            const blk = dataCw.slice(off, off + g1d);
            off += g1d;
            dataBlocks.push(blk);
            ecBlocks.push(qrRsEncode(blk, ecLen));
        }
        for (let b = 0; b < g2b; b++) {
            const blk = dataCw.slice(off, off + g2d);
            off += g2d;
            dataBlocks.push(blk);
            ecBlocks.push(qrRsEncode(blk, ecLen));
        }
        const streamCw = [];
        const maxDataLen = Math.max(g1d, g2d);
        for (let i = 0; i < maxDataLen; i++) {
            for (let b = 0; b < dataBlocks.length; b++) {
                if (i < dataBlocks[b].length) streamCw.push(dataBlocks[b][i]);
            }
        }
        for (let i = 0; i < ecLen; i++) {
            for (let b = 0; b < ecBlocks.length; b++) streamCw.push(ecBlocks[b][i]);
        }
        const streamBits = [];
        for (let i = 0; i < streamCw.length; i++) {
            for (let j = 7; j >= 0; j--) streamBits.push((streamCw[i] >>> j) & 1);
        }

        const n = 17 + 4 * ver;
        const base = Array.from({ length: n }, function () { return new Array(n).fill(null); });

        function setFinder(r, c) {
            for (let dr = -1; dr <= 7; dr++) {
                for (let dc = -1; dc <= 7; dc++) {
                    const rr = r + dr, cc = c + dc;
                    if (rr < 0 || rr >= n || cc < 0 || cc >= n) continue;
                    const inOuter = (dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6);
                    if (!inOuter) {
                        base[rr][cc] = 0;
                    } else if (dr === 0 || dr === 6 || dc === 0 || dc === 6 || (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4)) {
                        base[rr][cc] = 1;
                    } else {
                        base[rr][cc] = 0;
                    }
                }
            }
        }
        setFinder(0, 0);
        setFinder(0, n - 7);
        setFinder(n - 7, 0);

        for (let i = 0; i < align.length; i++) {
            for (let j = 0; j < align.length; j++) {
                const ar = align[i], ac = align[j];
                if (base[ar][ac] !== null) continue;
                for (let dr = -2; dr <= 2; dr++) {
                    for (let dc = -2; dc <= 2; dc++) {
                        base[ar + dr][ac + dc] = (Math.max(Math.abs(dr), Math.abs(dc)) === 1) ? 0 : 1;
                    }
                }
            }
        }

        for (let i = 8; i < n - 8; i++) {
            if (base[6][i] === null) base[6][i] = (i % 2 === 0) ? 1 : 0;
            if (base[i][6] === null) base[i][6] = (i % 2 === 0) ? 1 : 0;
        }
        base[n - 8][8] = 1;

        for (let i = 0; i < 9; i++) {
            if (base[8][i] === null) base[8][i] = 0;
            if (base[i][8] === null) base[i][8] = 0;
        }
        for (let i = 0; i < 8; i++) {
            if (base[8][n - 1 - i] === null) base[8][n - 1 - i] = 0;
            if (base[n - 1 - i][8] === null) base[n - 1 - i][8] = 0;
        }
        if (ver >= 7) {
            const vb = qrVersionBits(ver);
            for (let i = 0; i < 18; i++) {
                const bit = (vb >>> i) & 1;
                const r = Math.floor(i / 3);
                const c = n - 11 + (i % 3);
                base[r][c] = bit;
                base[c][r] = bit;
            }
        }

        const isFunc = Array.from({ length: n }, function (_, r) {
            return Array.from({ length: n }, function (__, c) { return base[r][c] !== null; });
        });

        let bitIdx = 0;
        let up = true;
        for (let col = n - 1; col >= 1; col -= 2) {
            if (col === 6) col--;
            for (let step = 0; step < n; step++) {
                const r = up ? (n - 1 - step) : step;
                for (let dx = 0; dx < 2; dx++) {
                    const c = col - dx;
                    if (!isFunc[r][c]) {
                        base[r][c] = bitIdx < streamBits.length ? streamBits[bitIdx++] : 0;
                    }
                }
            }
            up = !up;
        }

        function maskFn(m, r, c) {
            switch (m) {
                case 0: return (r + c) % 2 === 0;
                case 1: return r % 2 === 0;
                case 2: return c % 3 === 0;
                case 3: return (r + c) % 3 === 0;
                case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
                case 5: return ((r * c) % 2 + (r * c) % 3) === 0;
                case 6: return (((r * c) % 2 + (r * c) % 3) % 2) === 0;
                default: return (((r + c) % 2 + (r * c) % 3) % 2) === 0;
            }
        }

        function applyFormat(mat, m) {
            const fb = qrFormatBits(m);
            for (let i = 0; i < 6; i++) mat[i][8] = (fb >>> i) & 1;
            mat[7][8] = (fb >>> 6) & 1;
            mat[8][8] = (fb >>> 7) & 1;
            mat[8][7] = (fb >>> 8) & 1;
            for (let i = 9; i < 15; i++) mat[8][14 - i] = (fb >>> i) & 1;
            for (let i = 0; i < 8; i++) mat[8][n - 1 - i] = (fb >>> i) & 1;
            for (let i = 8; i < 15; i++) mat[n - 15 + i][8] = (fb >>> i) & 1;
            mat[n - 8][8] = 1;
        }

        function penaltyScore(mat) {
            let score = 0;
            for (let r = 0; r < n; r++) {
                let run = 1;
                for (let c = 1; c < n; c++) {
                    if (mat[r][c] === mat[r][c - 1]) run++;
                    else { if (run >= 5) score += 3 + (run - 5); run = 1; }
                }
                if (run >= 5) score += 3 + (run - 5);
            }
            for (let c = 0; c < n; c++) {
                let run = 1;
                for (let r = 1; r < n; r++) {
                    if (mat[r][c] === mat[r - 1][c]) run++;
                    else { if (run >= 5) score += 3 + (run - 5); run = 1; }
                }
                if (run >= 5) score += 3 + (run - 5);
            }
            for (let r = 0; r < n - 1; r++) {
                for (let c = 0; c < n - 1; c++) {
                    const v = mat[r][c];
                    if (v === mat[r][c + 1] && v === mat[r + 1][c] && v === mat[r + 1][c + 1]) score += 3;
                }
            }
            return score;
        }

        let bestMat = null;
        let bestScore = Infinity;
        for (let m = 0; m < 8; m++) {
            const mat = base.map(function (row, r) {
                return row.map(function (val, c) {
                    return isFunc[r][c] ? val : (maskFn(m, r, c) ? (val ^ 1) : val);
                });
            });
            applyFormat(mat, m);
            const sc = penaltyScore(mat);
            if (sc < bestScore) {
                bestScore = sc;
                bestMat = mat;
            }
        }
        return bestMat;
    }

    function renderQrSvg(text, size) {
        const px = Number(size) > 0 ? Math.round(Number(size)) : 160;
        const mat = buildQrMatrix(text);
        if (!mat) {
            return '<div class="text-muted mono" style="font-size:0.75rem;">QR nedostupan</div>';
        }
        const n = mat.length;
        const quiet = 4;
        const dim = n + quiet * 2;
        let pathD = '';
        for (let r = 0; r < n; r++) {
            for (let c = 0; c < n; c++) {
                if (mat[r][c] === 1) {
                    pathD += 'M' + (c + quiet) + ',' + (r + quiet) + 'h1v1h-1z';
                }
            }
        }
        return '<svg class="qr-svg" xmlns="http://www.w3.org/2000/svg" width="' + px + '" height="' + px +
            '" viewBox="0 0 ' + dim + ' ' + dim + '" shape-rendering="crispEdges" role="img" aria-label="QR kod">' +
            '<rect width="' + dim + '" height="' + dim + '" fill="#FFFFFF"/>' +
            '<path d="' + pathD + '" fill="#000000"/>' +
            '</svg>';
    }

    function getDeviceQrUrl(devOrSerial, kind) {
        const routeKind = kind === 'device' ? 'device' : 'karton';
        let rawId = '';
        if (typeof devOrSerial === 'string') {
            rawId = devOrSerial.trim();
        } else if (devOrSerial && typeof devOrSerial === 'object') {
            const hw = devOrSerial.hw || {};
            rawId = String(
                devOrSerial.serial_number ||
                devOrSerial.serial ||
                hw.serial ||
                hw.serial_number ||
                devOrSerial.device_id ||
                devOrSerial.computer_name ||
                ''
            ).trim();
        }
        const fallbackOrigin = (typeof window !== 'undefined' && window.location && window.location.origin) ? window.location.origin : '';
        const base = String(state.publicUrl || fallbackOrigin || '').trim().replace(/\/+$/, '');
        return base + '/' + routeKind + '/' + encodeURIComponent(rawId);
    }

    // =========================================================================
    // Low Disk Warning baner (bez emoji)
    // =========================================================================
    function updateLowDiskBanner(data) {
        const banner = document.getElementById('low-disk-warning-banner');
        if (!banner || !data) return;
        const du = data.disk_usage || {};
        const isCrit = Boolean(data.critical_disk_warning || du.critical_disk_warning);
        const isLow = Boolean(data.low_disk_warning || du.low_disk_warning || isCrit);
        if (!isLow) {
            banner.style.display = 'none';
            return;
        }
        const badgeEl = document.getElementById('low-disk-warning-badge');
        const textEl = document.getElementById('low-disk-warning-text');
        const statsEl = document.getElementById('low-disk-warning-stats');
        const freeGb = du.free_gb !== undefined ? du.free_gb : 0;
        const usedPct = du.used_pct !== undefined ? du.used_pct : 0;

        banner.classList.toggle('is-warning', !isCrit);
        if (badgeEl) badgeEl.textContent = isCrit ? 'CRITICAL_DISK_WARNING (< 5 GB)' : 'LOW_DISK_WARNING (< 10 GB)';
        if (textEl) textEl.textContent = du.status_message || data.status_message || ('Slobodan prostor na disku: ' + freeGb + ' GB.');
        if (statsEl) {
            statsEl.className = 'badge mono ' + (isCrit ? 'badge-danger' : 'badge-warning');
            statsEl.textContent = freeGb + ' GB slobodno (' + usedPct + '% zauzeto)';
        }
        banner.style.display = 'flex';
    }

    // =========================================================================
    // Sat i inicijalizacija shell događaja
    // =========================================================================
    function updateClock() {
        const el = document.getElementById('clock-display');
        if (!el) return;
        const now = new Date();
        el.textContent = now.toTimeString().substring(0, 8);
    }

    function bindShellEvents() {
        // Admin Token Modal dugmad
        const saveBtn = document.getElementById('btn-admin-token-save');
        const clearBtn = document.getElementById('btn-admin-token-clear');
        const cancelBtn = document.getElementById('btn-admin-token-cancel');
        const closeBtn = document.getElementById('btn-admin-token-close');
        const input = document.getElementById('admin-token-input');
        const adminModal = document.getElementById('admin-token-modal');
        const userLoginBtn = document.getElementById('btn-auth-user-login');
        const userLogoutBtn = document.getElementById('btn-auth-user-logout');
        const userNameInput = document.getElementById('auth-login-username');
        const userPassInput = document.getElementById('auth-login-password');

        if (userLoginBtn) {
            userLoginBtn.addEventListener('click', async function () {
                const uname = userNameInput ? userNameInput.value.trim() : '';
                const upass = userPassInput ? userPassInput.value : '';
                const st = document.getElementById('admin-token-status');
                if (!uname || !upass) {
                    if (st) {
                        st.className = 'badge badge-danger';
                        st.textContent = 'Unesite korisničko ime i lozinku';
                    }
                    return;
                }
                userLoginBtn.disabled = true;
                try {
                    const res = await fetch('/auth/login', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'Accept': 'application/json'
                        },
                        body: JSON.stringify({ username: uname, password: upass })
                    });
                    const data = await res.json().catch(function () { return {}; });
                    if (!res.ok) {
                        if (st) {
                            st.className = 'badge badge-danger';
                            st.textContent = data.error || 'Neispravno korisničko ime ili lozinka.';
                        }
                        return;
                    }
                    if (userPassInput) userPassInput.value = '';
                    await fetchCurrentUser();
                    if (typeof window.applyUserPermissionsToNav === 'function') {
                        window.applyUserPermissionsToNav();
                    }
                    showToast('Uspešna prijava: ' + uname, 'success', 2400);
                    settleAdminModal(true, '__COOKIE_SESSION__');
                } catch (err) {
                    if (st) {
                        st.className = 'badge badge-danger';
                        st.textContent = 'Greška pri prijavi: ' + (err.message || err);
                    }
                } finally {
                    userLoginBtn.disabled = false;
                }
            });
        }
        if (userPassInput) {
            userPassInput.addEventListener('keydown', function (ev) {
                if (ev.key === 'Enter' && userLoginBtn) {
                    ev.preventDefault();
                    userLoginBtn.click();
                }
            });
        }
        if (userLogoutBtn) {
            userLogoutBtn.addEventListener('click', function () {
                logoutUser();
            });
        }

        if (saveBtn) {
            saveBtn.addEventListener('click', function () {
                const val = input ? input.value.trim() : '';
                if (!val) {
                    const st = document.getElementById('admin-token-status');
                    if (st) {
                        st.className = 'badge badge-danger';
                        st.textContent = 'Unesite token pre čuvanja';
                    }
                    if (input) input.focus();
                    return;
                }
                setAdminToken(val);
                showToast('Admin token je sačuvan za ovu sesiju.', 'success', 2400);
                settleAdminModal(true, val);
            });
        }
        if (clearBtn) {
            clearBtn.addEventListener('click', function () {
                setAdminToken('');
                if (input) input.value = '';
                showToast('Admin token je obrisan.', 'info', 2200);
            });
        }
        if (cancelBtn) cancelBtn.addEventListener('click', function () { closeAdminModal('cancel'); });
        if (closeBtn) closeBtn.addEventListener('click', function () { closeAdminModal('cancel'); });
        if (input) {
            input.addEventListener('keydown', function (ev) {
                if (ev.key === 'Enter' && saveBtn) {
                    ev.preventDefault();
                    saveBtn.click();
                }
            });
        }
        if (adminModal) {
            adminModal.addEventListener('click', function (ev) {
                if (ev.target === adminModal) closeAdminModal('cancel');
            });
        }

        // Confirm Modal dugmad
        const cOk = document.getElementById('btn-confirm-command-action');
        const cCancel = document.getElementById('btn-confirm-command-cancel');
        const cClose = document.getElementById('btn-confirm-command-close');
        const cModal = document.getElementById('command-confirm-modal');
        if (cOk) cOk.addEventListener('click', function () { closeConfirmModal(true); });
        if (cCancel) cCancel.addEventListener('click', function () { closeConfirmModal(false); });
        if (cClose) cClose.addEventListener('click', function () { closeConfirmModal(false); });
        if (cModal) {
            cModal.addEventListener('click', function (ev) {
                if (ev.target === cModal) closeConfirmModal(false);
            });
        }

        // Fullscreen Modal dugmad
        const fsClose = document.getElementById('btn-screen-fullscreen-close');
        const fsModal = document.getElementById('screen-fullscreen-modal');
        if (fsClose) fsClose.addEventListener('click', closeFullscreenScreen);
        if (fsModal) {
            fsModal.addEventListener('click', function (ev) {
                if (ev.target === fsModal) closeFullscreenScreen();
            });
        }

        // Globalni Escape ključ za zatvaranje aktivnih modala
        document.addEventListener('keydown', function (ev) {
            if (ev.key !== 'Escape') return;
            if (fsModal && fsModal.classList.contains('open')) {
                closeFullscreenScreen();
            } else if (cModal && cModal.classList.contains('open')) {
                closeConfirmModal(false);
            } else if (adminModal && adminModal.classList.contains('open')) {
                closeAdminModal('cancel');
            }
        });
    }

    function initCoreShell() {
        hydrateIcons(document);
        let savedTheme = 'dark';
        try {
            const t = localStorage.getItem(THEME_STORAGE_KEY);
            if (t === 'light' || t === 'dark') savedTheme = t;
        } catch (e) {}
        setTheme(savedTheme);

        let collapsed = false;
        try {
            collapsed = localStorage.getItem(SIDEBAR_STORAGE_KEY) === '1';
        } catch (e) {}
        applySidebarState(collapsed);

        updateAdminSessionUI();
        updateClock();
        window.setInterval(updateClock, 1000);
        bindShellEvents();
    }

    // Javni WIS namespace
    window.WIS = {
        state: state,
        api: api,
        adminFetch: adminFetch,
        getAdminToken: getAdminToken,
        setAdminToken: setAdminToken,
        openAdminModal: openAdminModal,
        closeAdminModal: closeAdminModal,
        updateAdminSessionUI: updateAdminSessionUI,
        hasPermission: hasPermission,
        fetchCurrentUser: fetchCurrentUser,
        logoutUser: logoutUser,
        confirmAction: confirmAction,
        closeConfirmModal: closeConfirmModal,
        showToast: showToast,
        escapeHtml: escapeHtml,
        formatBytes: formatBytes,
        formatDuration: formatDuration,
        formatDateTime: formatDateTime,
        renderMarkdown: renderMarkdown,
        copyText: copyText,
        icon: icon,
        hydrateIcons: hydrateIcons,
        setTheme: setTheme,
        toggleTheme: toggleTheme,
        getTheme: getTheme,
        toggleSidebar: toggleSidebar,
        openFullscreenScreen: openFullscreenScreen,
        closeFullscreenScreen: closeFullscreenScreen,
        updateLowDiskBanner: updateLowDiskBanner,
        getAutopilotBadge: getAutopilotBadge,
        getSmartBadge: getSmartBadge,
        getWarrantyBadge: getWarrantyBadge,
        getHandoverBadge: getHandoverBadge,
        renderPhaseStepper: renderPhaseStepper,
        renderQrSvg: renderQrSvg,
        getDeviceQrUrl: getDeviceQrUrl,
        deviceIsCompleted: deviceIsCompleted,
        deviceLiveStatus: deviceLiveStatus
    };

    // Globalne funkcije radi ugovora i kompatibilnosti
    window.deviceIsCompleted = deviceIsCompleted;
    window.deviceLiveStatus = deviceLiveStatus;

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initCoreShell);
    } else {
        initCoreShell();
    }
})(window, document);
