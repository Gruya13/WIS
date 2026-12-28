/* ============================================================================
 * WIS Service — Klizni Cockpit Drawer (js/cockpit.js)
 * 6 tabova: Pregled (status + specifikacije + handover), Monitor (1 Hz ekran + merači),
 * Logovi (SSE), Komande (11 + ACK), Karton (Print/PDF + JSON + MD), Istorija (AGY forma).
 * 0 emoji karaktera, 0 native dijaloga, strogo bez mock telemetrije.
 * ============================================================================ */

(function (window, document) {
    'use strict';

    const PHASE_NAMES = {
        1: '1. WinPE & Mreža',
        2: '2. DISM & OEM Drajveri',
        3: '3. OOBE & Optimizacija',
        4: '4. Drajveri & Aplikacije',
        5: '5. Zakrpe & Stres Test',
        6: '6. Finalizacija & Predaja'
    };

    const COMMAND_GROUPS = [
        {
            title: 'Tok instalacije',
            icon: 'play',
            items: [
                { action: 'retry_phase', label: 'Ponovi fazu', desc: 'Ponovo pokreće trenutnu fazu od početka.', variant: 'secondary' },
                { action: 'jump_to_phase', label: 'Skoči na fazu', desc: 'Prebacuje instalaciju na izabranu fazu (2–6).', variant: 'primary', paramType: 'phase' },
                { action: 'skip_step', label: 'Preskoči korak', desc: 'Preskače problematičan korak po opcionom step_id identifikatoru.', variant: 'warning', paramType: 'step_id' },
                { action: 'unlock_driver_gate', label: 'Otključaj driver gate', desc: 'Dozvoljava nastavak uprkos blokadi drajvera.', variant: 'warning', paramType: 'reason' },
                { action: 're_resolve_drivers', label: 'Ponovo reši drajvere', desc: 'Ponovo pokreće uparivanje OEM i Catalog drajvera.', variant: 'secondary' },
                { action: 'apply_payload_update', label: 'Primeni payload ažuriranje', desc: 'Preuzima najnoviji WIS payload sa ServisHub-a.', variant: 'violet', paramType: 'mode' }
            ]
        },
        {
            title: 'Restart i boot režimi',
            icon: 'refresh',
            items: [
                { action: 'reboot_and_resume', label: 'Restart i nastavak', desc: 'Restartuje stanicu i nastavlja tekući WIS tok.', variant: 'secondary' },
                { action: 'reboot_uefi', label: 'Restart u UEFI / BIOS', desc: 'Šalje stanicu direktno u UEFI firmware podešavanja.', variant: 'warning' },
                { action: 'reboot_pxe', label: 'Restart u PXE mrežu', desc: 'Restartuje stanicu radi ponovnog mrežnog buta.', variant: 'warning' }
            ]
        },
        {
            title: 'Prekid instalacije',
            icon: 'power',
            items: [
                { action: 'cancel', label: 'Otkaži (Cancel)', desc: 'Bezbedno otkazuje dalju automatizaciju i zaustavlja tok.', variant: 'danger', danger: true },
                { action: 'abort', label: 'Prinudni prekid (Abort)', desc: 'Hitno prekida sve aktivne korake na klijentu.', variant: 'danger', danger: true }
            ]
        }
    ];

    let initialized = false;
    let currentDevKey = null;
    let currentTab = 'overview';
    let overviewDetailView = null;
    let currentRecord = null;
    let currentReportData = null;

    // Resursi koji se moraju očistiti pri promeni taba / zatvaranju
    let mirrorTimer = null;
    let isPollingFrame = false;
    let lastMirrorUrl = '';
    let lastMirrorMeta = '';
    let logEventSource = null;
    let logLines = [];
    let logQuery = '';
    let logLevel = 'ALL';
    let logAutoScroll = true;

    // Parametri komandi u tabu commands
    const cmdParamsState = {
        jump_phase: '2',
        skip_step_id: '',
        unlock_reason: '',
        payload_mode: 'scripts_only'
    };

    function getWIS() {
        return window.WIS;
    }

    function getActiveDevice() {
        const WIS = getWIS();
        const devs = WIS.state.devices || {};
        let live = currentDevKey ? devs[currentDevKey] : null;
        if (!live && currentDevKey) {
            const low = String(currentDevKey).trim().toLowerCase();
            const suffixMatch = low.match(/^tk-(?:laptop|desktop|mini-?pc|server|workstation)-([a-z0-9]+)$/);
            const suffixSn = suffixMatch ? suffixMatch[1] : '';
            const keys = Object.keys(devs);
            for (let i = 0; i < keys.length; i++) {
                const v = devs[keys[i]];
                if (!v || typeof v !== 'object') continue;
                const vhw = v.hw || {};
                const cands = [keys[i], v.device_id, v.computer_name, v.serial_number, vhw.serial];
                if (cands.some(function (c) {
                    if (!c) return false;
                    const s = String(c).trim().toLowerCase();
                    return s === low || (suffixSn && s === suffixSn) || s.endsWith('-' + low);
                })) {
                    live = v;
                    break;
                }
            }
        }
        const rep = currentDevKey ? (reportCacheByDev[currentDevKey] || null) : null;
        if (live && rep) {
            const merged = Object.assign({}, rep, live);
            merged.hw = Object.assign({}, rep.hw || {}, live.hw || {});
            merged.apps = Object.assign({}, rep.apps || {}, live.apps || {});
            merged.latest_report = live.latest_report || rep;
            return merged;
        }
        if (live) return live;
        if (currentRecord && rep) {
            const mergedR = Object.assign({}, currentRecord, rep);
            mergedR.hw = Object.assign({}, currentRecord.hw || {}, rep.hw || {});
            mergedR.latest_report = rep;
            return mergedR;
        }
        if (rep) return rep;
        if (currentRecord) return currentRecord;
        return null;
    }

    function getDeviceTitle(key, d) {
        if (!d) return key || 'Radna stanica';
        const hw = d.hw || {};
        const model = ((hw.manufacturer || d.manufacturer || '') + ' ' + (hw.model || d.model || '')).trim();
        return model || d.computer_name || key;
    }

    function getDeviceSerial(d) {
        if (!d) return '';
        const hw = d.hw || {};
        return d.serial_number || d.serial || hw.serial || hw.serial_number || '';
    }

    function stopMirror() {
        if (mirrorTimer) {
            window.clearInterval(mirrorTimer);
            mirrorTimer = null;
        }
        isPollingFrame = false;
    }

    function closeLogStream() {
        if (logEventSource) {
            try { logEventSource.close(); } catch (e) {}
            logEventSource = null;
        }
    }

    function cleanupActiveTabResources() {
        stopMirror();
        closeLogStream();
    }

    function updateHeader() {
        const WIS = getWIS();
        const titleEl = document.getElementById('cockpit-header-title');
        const subEl = document.getElementById('cockpit-header-sub');
        const badgesEl = document.getElementById('cockpit-header-badges');
        const d = getActiveDevice();

        if (titleEl) {
            titleEl.textContent = getDeviceTitle(currentDevKey, d);
        }
        if (subEl) {
            const parts = [];
            const host = (d && (d.computer_name || d.device_id)) || currentDevKey || '-';
            parts.push('Host: ' + host);
            const sn = getDeviceSerial(d);
            if (sn) parts.push('S/N: ' + sn);
            if (d && d.client_ip) parts.push('IP: ' + d.client_ip);
            if (d && d.is_online === false && !WIS.state.devices[currentDevKey]) parts.push('Arhiviran karton');
            subEl.textContent = parts.join(' | ');
        }
        if (badgesEl) {
            if (!d) {
                badgesEl.innerHTML = '';
                return;
            }
            const badges = [];
            badges.push(WIS.getHandoverBadge(d));
            badges.push(WIS.getAutopilotBadge(d));
            const smartHtml = WIS.getSmartBadge(d);
            if (smartHtml) badges.push(smartHtml);
            const warrHtml = WIS.getWarrantyBadge(d);
            if (warrHtml) badges.push(warrHtml);
            badgesEl.innerHTML = badges.join(' ');
        }
    }

    function updateStatusFooter() {
        const WIS = getWIS();
        const footer = document.getElementById('cockpit-drawer-footer');
        if (!footer) return;
        const d = getActiveDevice();
        if (!d || !currentDevKey) {
            footer.innerHTML = '';
            return;
        }
        const m = extractOverviewMetrics(d);
        footer.innerHTML =
            '<div id="ck-device-status-card">' +
                '<div class="cockpit-status-bar-top">' +
                    '<span class="cockpit-status-bar-title">' + WIS.icon('activity', 14) + '<span id="ck-phase-title">' + WIS.escapeHtml(m.phaseName) + '</span></span>' +
                    '<div class="cockpit-status-bar-badges">' +
                        '<span id="ck-duration" class="badge badge-neutral mono tabular-nums">' + WIS.icon('clock', 12) + WIS.escapeHtml(m.duration) + '</span>' +
                        '<span id="ck-prog-num" class="badge badge-accent mono tabular-nums">' + m.prog + '%</span>' +
                    '</div>' +
                '</div>' +
                '<div id="ck-stepper-wrap" style="margin-top:4px;">' + WIS.renderPhaseStepper(m.phase, { completed: m.completed, warning: Boolean(d.cooling_verified === false && m.completed) }) + '</div>' +
                '<div id="ck-live-status" class="cockpit-status-live" style="margin-top:4px;" title="' + WIS.escapeHtml(m.liveStatus) + '">' + WIS.escapeHtml(m.liveStatus) + '</div>' +
            '</div>';
    }

    function syncTabButtons() {
        const WIS = getWIS();
        const tabsEl = document.getElementById('cockpit-tabs');
        if (!tabsEl) return;
        const restrict = Boolean(WIS && WIS.state && WIS.state.currentUser && typeof WIS.hasPermission === 'function');
        const canCmd = !restrict || WIS.hasPermission('commands');
        const canRec = !restrict || WIS.hasPermission('records');
        const btns = tabsEl.querySelectorAll('[data-cockpit-tab]');
        for (let i = 0; i < btns.length; i++) {
            const tabKey = btns[i].getAttribute('data-cockpit-tab');
            let visible = true;
            if (tabKey === 'commands') visible = canCmd;
            else if (tabKey === 'report' || tabKey === 'history') visible = canRec;
            btns[i].style.display = visible ? '' : 'none';
            const active = tabKey === currentTab;
            btns[i].classList.toggle('active', active);
            btns[i].setAttribute('aria-selected', active ? 'true' : 'false');
        }
    }

    // =========================================================================
    // TAB 1: PREGLED & 1 HZ EKRAN
    // =========================================================================
    function extractOverviewMetrics(d) {
        const WIS = getWIS();
        const safeD = d || {};
        const hw = safeD.hw || {};
        const rep = (currentDevKey && reportCacheByDev[currentDevKey]) || safeD.latest_report || null;
        const hwt = (rep && rep.hwtest && Array.isArray(rep.hwtest.tests))
            ? rep.hwtest
            : (safeD.hwtest && Array.isArray(safeD.hwtest.tests) ? safeD.hwtest : null);
        const tMap = getHwTestMap(hwt);
        const autoCpu = (tMap.auto_cpu && tMap.auto_cpu.details) || null;
        const autoDisk = (tMap.auto_disk && tMap.auto_disk.details) || null;
        const phase = Math.max(1, Math.min(6, Number(safeD.phase) || (WIS.deviceIsCompleted(safeD) ? 6 : 1)));
        const completed = WIS.deviceIsCompleted(safeD);
        const progRaw = safeD.worker_progress !== undefined && safeD.worker_progress !== null
            ? Number(safeD.worker_progress)
            : (completed ? 100 : 0);
        const prog = Number.isFinite(progRaw) ? Math.max(0, Math.min(100, Math.round(progRaw))) : 0;

        // CPU
        const cpuName = hw.cpu || (autoCpu && autoCpu.cpu_name) || 'N/A';
        const cpuPct = safeD.cpu_percent !== undefined && safeD.cpu_percent !== null
            ? Number(safeD.cpu_percent)
            : (safeD.cpu_usage !== undefined && safeD.cpu_usage !== null ? Number(safeD.cpu_usage) : null);
        const cpuValid = cpuPct !== null && Number.isFinite(cpuPct);

        // Termika (Strict No-Mock: live temp ili realno izmereni peak_temp_c iz auto_cpu testa)
        const rawTempVal = safeD.cpu_temp !== undefined && safeD.cpu_temp !== null
            ? safeD.cpu_temp
            : (safeD.temp !== undefined && safeD.temp !== null ? safeD.temp : safeD.temperature);
        let tempNum = rawTempVal !== undefined && rawTempVal !== null && rawTempVal !== '' ? Number(rawTempVal) : null;
        let tempSubNote = '';
        if ((tempNum === null || !Number.isFinite(tempNum)) && autoCpu && autoCpu.peak_temp_c !== undefined && autoCpu.peak_temp_c !== null) {
            const pt = Number(autoCpu.peak_temp_c);
            if (Number.isFinite(pt) && pt > 0) {
                tempNum = pt;
                tempSubNote = 'Peak u stres testu';
            }
        }
        const tempValid = tempNum !== null && Number.isFinite(tempNum);

        // RAM
        const ramPctVal = safeD.ram_percent !== undefined && safeD.ram_percent !== null
            ? safeD.ram_percent
            : safeD.memory_percent;
        const ramPct = ramPctVal !== undefined && ramPctVal !== null && ramPctVal !== '' ? Number(ramPctVal) : null;
        const ramValid = ramPct !== null && Number.isFinite(ramPct);
        let ramText = 'N/A';
        if (safeD.ram_used !== undefined && safeD.ram_used !== null && safeD.ram_total !== undefined && safeD.ram_total !== null) {
            const u = String(safeD.ram_used).toLowerCase().includes('gb') ? String(safeD.ram_used) : (safeD.ram_used + ' GB');
            const t = String(safeD.ram_total).toLowerCase().includes('gb') ? String(safeD.ram_total) : (safeD.ram_total + ' GB');
            ramText = u + ' / ' + t;
        } else if (safeD.ram_used !== undefined && safeD.ram_used !== null) {
            ramText = String(safeD.ram_used).toLowerCase().includes('gb') ? String(safeD.ram_used) : (safeD.ram_used + ' GB');
        } else if (hw.ram) {
            ramText = String(hw.ram);
        }

        // SMART (live ili realni rezultat auto_disk testa)
        const smart = safeD.smart || (safeD.tab_data && safeD.tab_data.smart) || null;
        const ssdPctRaw = smart
            ? (smart.SsdHealth !== undefined && smart.SsdHealth !== null ? smart.SsdHealth : smart.ssd_health)
            : null;
        const ssdPct = ssdPctRaw !== undefined && ssdPctRaw !== null && ssdPctRaw !== '' ? Number(ssdPctRaw) : null;
        const ssdValid = ssdPct !== null && Number.isFinite(ssdPct);
        const diskTempRaw = smart
            ? (smart.Temperature !== undefined && smart.Temperature !== null ? smart.Temperature : smart.temperature)
            : null;
        const diskTemp = diskTempRaw !== undefined && diskTempRaw !== null && diskTempRaw !== '' ? Number(diskTempRaw) : null;
        let smartCat = smart ? String(smart.Category || smart.category || 'N/A') : 'N/A';
        if (!smart && autoDisk) {
            smartCat = autoDisk.smart_predict_fail ? 'CRITICAL' : 'SMART OK';
            if (autoDisk.seq_read_mbs && autoDisk.seq_write_mbs) {
                smartCat += ' · ' + Math.round(Number(autoDisk.seq_read_mbs)) + '/' + Math.round(Number(autoDisk.seq_write_mbs)) + ' MB/s';
            }
        }

        // Garancija & drajveri
        const warranty = safeD.warranty || (safeD.oem && safeD.oem.warranty) || (safeD.tab_data && safeD.tab_data.warranty) || (safeD.latest_report && safeD.latest_report.warranty) || null;
        const driverSource = safeD.driver_source || (safeD.oem && safeD.oem.source) || (safeD.drivers && safeD.drivers.source) || 'N/A';

        return {
            phase: phase,
            phaseName: PHASE_NAMES[phase] || ('Faza ' + phase),
            completed: completed,
            prog: prog,
            liveStatus: WIS.deviceLiveStatus(safeD),
            duration: safeD.duration_formatted || (safeD.duration_seconds ? WIS.formatDuration(safeD.duration_seconds) : 'U toku'),
            cpuName: cpuName,
            cpuPct: cpuValid ? Math.max(0, Math.min(100, cpuPct)) : null,
            tempNum: tempValid ? tempNum : null,
            tempSubNote: tempSubNote,
            ramPct: ramValid ? Math.max(0, Math.min(100, ramPct)) : null,
            ramText: ramText,
            smartCat: smartCat,
            ssdPct: ssdValid ? Math.max(0, Math.min(100, ssdPct)) : null,
            diskTemp: diskTemp !== null && Number.isFinite(diskTemp) ? diskTemp : null,
            apps: safeD.apps || {},
            autopilot: safeD.autopilot || null,
            warranty: warranty,
            driverSource: driverSource
        };
    }

    // =========================================================================
    // Specifikacije & Periferije u stilu nalepnice (1:1 LabelPrintService.cs)
    // =========================================================================
    const reportCacheByDev = {};
    const reportFetchInFlight = {};

    function cleanLabelVal(raw) {
        if (raw === undefined || raw === null) return '';
        let t = String(raw).trim();
        if (!t) return '';
        const low = t.toLowerCase();
        if (low === 'n/a' || low === 'none' || low === 'nepoznato' ||
            low.indexOf('učitavanje') === 0 || low.indexOf('detekcija') === 0 ||
            low.indexOf('greška') === 0 || low.indexOf('default string') === 0 ||
            low.indexOf('to be filled') === 0 || low.indexOf('system product name') === 0 ||
            low === 'standardni pc') {
            return '';
        }
        t = t.replace(/\(R\)/gi, '').replace(/\(TM\)/gi, '').replace(/[®™]/g, '');
        return t.replace(/\s+/g, ' ').trim();
    }

    function formatCpuShort(raw) {
        let cpu = cleanLabelVal(raw);
        if (!cpu) return '';
        cpu = cpu.replace(/\s*CPU\s*@\s*[\d.]+\s*GHz/gi, '');
        cpu = cpu.replace(/\s*@\s*[\d.]+\s*GHz/gi, '');
        cpu = cpu.replace(/\s+with\s+Radeon.*$/i, '');
        cpu = cpu.replace(/\b\d+(?:th|st|nd|rd)\s+Gen\s+/gi, '');
        cpu = cpu.replace(/\s+(?:\d+-Core|Processor)\b.*$/i, '');
        cpu = cpu.replace(/^(?:Intel|AMD)\s+/i, '');
        cpu = cpu.replace(/\bCore\s+(Ultra\b)/i, '$1');
        cpu = cpu.replace(/\s+vPro\b.*$/i, '');
        return cpu.trim();
    }

    function formatRamShort(hw, autoRam) {
        const s = cleanLabelVal(hw.ram || hw.ram_summary);
        if (s) {
            const mParens = s.match(/([\d.,]+)\s*GB.*?\(([^)]+)\)/i);
            if (mParens) {
                let tp = mParens[2].trim();
                if (tp.toLowerCase() === 'unknown' || tp.toLowerCase() === 'n/a') tp = '';
                return (mParens[1].replace(',', '.') + 'GB ' + tp).trim();
            }
            const mClean = s.match(/([\d.,]+)\s*GB\s*(DDR\d+[A-Za-z0-9]*)?/i);
            if (mClean) {
                return (mClean[1].replace(',', '.') + 'GB' + (mClean[2] ? ' ' + mClean[2].toUpperCase() : '')).trim();
            }
            return s.replace(/\s*RAM\b/gi, '').replace(/(\d)\s+GB/gi, '$1GB').trim();
        }
        const totalGb = (autoRam && autoRam.total_gb) || hw.ram_gb;
        if (totalGb) {
            const mt = (autoRam && autoRam.memory_type) ? String(autoRam.memory_type).trim().toUpperCase() : '';
            return (String(totalGb).replace(',', '.') + 'GB' + (mt && mt !== 'UNKNOWN' ? ' ' + mt : '')).trim();
        }
        return '';
    }

    function normalizeDiskGbLabel(gbNum) {
        if (!Number.isFinite(gbNum) || gbNum <= 0) return '';
        if (gbNum >= 900 && gbNum <= 1100) return '1TB';
        if (gbNum >= 1900 && gbNum <= 2100) return '2TB';
        if (gbNum >= 3800 && gbNum <= 4200) return '4TB';
        if (gbNum >= 1000) return String(Math.round((gbNum / 1000) * 10) / 10) + 'TB';
        return Math.round(gbNum) + 'GB';
    }

    function formatDiskShort(hw, autoDisk) {
        const candidates = [
            hw.disk,
            hw.storage,
            hw.storage_model,
            autoDisk && autoDisk.primary_model,
            autoDisk && autoDisk.disks_summary
        ];
        for (let i = 0; i < candidates.length; i++) {
            const raw = cleanLabelVal(candidates[i]);
            if (!raw) continue;
            const mEnd = raw.match(/\((\d+)\s*GB\)\s*$/i);
            if (mEnd) return normalizeDiskGbLabel(parseInt(mEnd[1], 10));
            const mTb = raw.match(/\b(\d+(?:[.,]\d+)?)\s*TB\b/i);
            if (mTb) return mTb[1].replace(',', '.') + 'TB';
            const mGb = raw.match(/\b(\d+)\s*GB\b/i);
            if (mGb) return normalizeDiskGbLabel(parseInt(mGb[1], 10));
            if (i === 0) return raw;
        }
        return '';
    }

    function isIgnoredGpu(name) {
        const low = name.toLowerCase();
        return low.indexOf('nema') === 0 ||
            low.indexOf('basic display') >= 0 ||
            low.indexOf('basic render') >= 0 ||
            low.indexOf('remote display') >= 0 ||
            low.indexOf('parsec') >= 0 ||
            low.indexOf('citrix') >= 0 ||
            low.indexOf('standardni vga') >= 0 ||
            low.indexOf('standard vga') >= 0 ||
            low.indexOf('virtual') >= 0;
    }

    function isIntegratedGpu(name) {
        const l = String(name || '').toLowerCase();
        if (l.indexOf('nvidia') >= 0 || l.indexOf('geforce') >= 0 || l.indexOf('quadro') >= 0 ||
            l.indexOf('rtx') >= 0 || l.indexOf('arc a') >= 0 || l.indexOf('radeon rx') >= 0 ||
            l.indexOf('radeon pro') >= 0 || l.indexOf(' rx ') >= 0) {
            return false;
        }
        if (l.indexOf('intel') >= 0) return true;
        if (l.indexOf('radeon graphics') >= 0 || l.indexOf('radeon(tm) graphics') >= 0 ||
            l.indexOf('vega') >= 0 || l.indexOf('radeon 610m') >= 0 ||
            l.indexOf('radeon 660m') >= 0 || l.indexOf('radeon 680m') >= 0 || l.indexOf('radeon 780m') >= 0) {
            return true;
        }
        return false;
    }

    function formatGpuShort(rawName, integrated) {
        const raw = cleanLabelVal(rawName);
        if (!raw) return '';
        let vendor = '';
        if (/intel/i.test(raw)) vendor = 'Intel';
        else if (/amd/i.test(raw)) vendor = 'AMD';
        else if (/nvidia/i.test(raw)) vendor = 'NVIDIA';

        let g = raw;
        g = g.replace(/^(?:Intel|AMD|NVIDIA)\s+/i, '');
        g = g.replace(/^GeForce\s+/i, '');
        g = g.replace(/\s+Laptop\s+GPU\b/gi, '');
        g = g.replace(/\s+Mobile\b/gi, '');
        g = g.replace(/\bGraphics\b/gi, '');
        g = g.replace(/\bGraphic\b/gi, '');
        g = g.replace(/\s+Max-Q.*$/i, '');
        g = g.replace(/\s+/g, ' ').trim();

        if (integrated) {
            if (/iris\s*xe/i.test(g)) return 'Iris Xe';
            if (!g) return vendor ? (vendor + ' GPU') : 'iGPU';
            if (g.toLowerCase() === 'arc') return 'Intel Arc';
            if (g.toLowerCase() === 'radeon') return 'AMD Radeon';
            if (g.toLowerCase() === 'gpu' && vendor) return vendor + ' GPU';
        }
        if (!g) return vendor ? (vendor + ' GPU') : 'GPU';
        return g;
    }

    function formatVramGb(raw) {
        if (raw === undefined || raw === null || raw === '') return '';
        if (typeof raw === 'number' && Number.isFinite(raw) && raw > 0) {
            if (raw >= 512) return Math.round(raw / 1024) + 'GB';
            return Math.round(raw) + 'MB';
        }
        const s = cleanLabelVal(raw);
        if (!s) return '';
        const mGb = s.match(/(\d+)\s*GB/i);
        if (mGb) return mGb[1] + 'GB';
        const mMb = s.match(/(\d+)\s*MB/i);
        if (mMb) {
            const mb = parseInt(mMb[1], 10);
            return mb >= 512 ? (Math.round(mb / 1024) + 'GB') : (mb + 'MB');
        }
        const numOnly = Number(s);
        if (Number.isFinite(numOnly) && numOnly > 0) {
            return numOnly >= 512 ? (Math.round(numOnly / 1024) + 'GB') : (Math.round(numOnly) + 'MB');
        }
        return '';
    }

    function formatDisplayShort(hw) {
        let disp = cleanLabelVal(hw.display || hw.screen);
        if (!disp) return '';
        disp = disp.replace(/\s*@\s*\d+\s*Hz.*$/i, '').trim();
        return disp;
    }

    function formatBatteryShort(hw, autoBat) {
        if (autoBat && autoBat.battery_present === false) return '';
        function fmtPct(v) {
            return Number(Math.max(0, Math.min(100, v)).toFixed(1)) + '%';
        }
        if (autoBat && autoBat.wear_percent !== undefined && autoBat.wear_percent !== null && autoBat.wear_percent !== '') {
            const wp = Number(autoBat.wear_percent);
            if (Number.isFinite(wp) && wp >= 0 && wp <= 100) {
                return fmtPct(wp);
            }
        }
        if (autoBat && autoBat.health_percent !== undefined && autoBat.health_percent !== null && autoBat.health_percent !== '') {
            const hp = Number(autoBat.health_percent);
            if (Number.isFinite(hp) && hp >= 0 && hp <= 100) {
                return fmtPct(100 - hp);
            }
        }
        const wearField = cleanLabelVal(hw.battery_wear);
        if (wearField) {
            if (/nema baterije/i.test(wearField)) return '';
            const mWear = wearField.match(/([\d]+(?:[.,]\d+)?)\s*%/);
            if (mWear) {
                const pct = parseFloat(mWear[1].replace(',', '.'));
                if (Number.isFinite(pct) && pct >= 0 && pct <= 100) {
                    return fmtPct(pct);
                }
            }
        }
        const healthField = cleanLabelVal(hw.battery_health);
        if (healthField) {
            if (/nema baterije/i.test(healthField)) return '';
            const mHealth = healthField.match(/([\d]+(?:[.,]\d+)?)\s*%/);
            if (mHealth) {
                const pct = parseFloat(mHealth[1].replace(',', '.'));
                if (Number.isFinite(pct) && pct >= 0 && pct <= 100) {
                    return fmtPct(100 - pct);
                }
            }
        }
        return '';
    }

    function shortenPeripheralLabel(raw) {
        const t = cleanLabelVal(raw);
        if (!t) return '';
        const low = t.toLowerCase();
        if (low.indexOf('bluetooth') >= 0) return '';
        if (low.indexOf('4g lte') >= 0 || low === 'wwan' || low === 'lte') return '4G LTE';
        if (low.indexOf('ir kamera') >= 0 || low.indexOf('ir camera') >= 0 || low === 'ir_camera') return 'IR kamera';
        if (low.indexOf('fingerprint') >= 0 || low.indexOf('otisak') >= 0) return 'Otisak prsta';
        if (low.indexOf('smartcard') >= 0 || low.indexOf('smart_card') >= 0) return 'SmartCard';
        if (low.indexOf('svetle') >= 0 || low.indexOf('backlit') >= 0) return 'Svetleća tastatura';
        if (low.indexOf('touchscreen') >= 0 || low === 'touch') return 'Touchscreen';
        if (low.indexOf('esim') >= 0) return 'eSIM';
        if (low.indexOf('nfc') >= 0) return 'NFC';
        return t;
    }

    function getHwTestMap(hwt) {
        const map = {};
        if (!hwt || !Array.isArray(hwt.tests)) return map;
        for (let i = 0; i < hwt.tests.length; i++) {
            const t = hwt.tests[i];
            if (t && t.id) map[String(t.id).toLowerCase()] = t;
        }
        return map;
    }

    function extractLabelSpecsAndPeripherals(d, reportOverride) {
        const safeD = d || {};
        const rep = reportOverride || safeD.latest_report || {};
        const sources = [
            rep && typeof rep.hw === 'object' ? rep.hw : null,
            safeD.latest_report && typeof safeD.latest_report.hw === 'object' ? safeD.latest_report.hw : null,
            safeD.hw && typeof safeD.hw === 'object' ? safeD.hw : null,
            safeD.tab_data && typeof safeD.tab_data.hardware === 'object' ? safeD.tab_data.hardware : null
        ].filter(Boolean);

        const hwMerged = {};
        for (let s = sources.length - 1; s >= 0; s--) {
            Object.assign(hwMerged, sources[s]);
        }

        function pickBool(key) {
            for (let s = 0; s < sources.length; s++) {
                const v = sources[s][key];
                if (v === true) return true;
                if (typeof v === 'string') {
                    const l = v.trim().toLowerCase();
                    if (l === 'true' || l === '1' || l === 'yes' || l === 'da') return true;
                }
            }
            return false;
        }

        const hwt = (rep && rep.hwtest && Array.isArray(rep.hwtest.tests))
            ? rep.hwtest
            : ((safeD.latest_report && safeD.latest_report.hwtest && Array.isArray(safeD.latest_report.hwtest.tests))
                ? safeD.latest_report.hwtest
                : (safeD.hwtest && Array.isArray(safeD.hwtest.tests) ? safeD.hwtest : null));
        const tMap = getHwTestMap(hwt);
        const autoGpu = (tMap.auto_gpu && tMap.auto_gpu.details) || null;
        const autoBat = (tMap.auto_battery && tMap.auto_battery.details) || null;
        const autoRam = (tMap.auto_ram && tMap.auto_ram.details) || null;
        const autoDisk = (tMap.auto_disk && tMap.auto_disk.details) || null;
        const kbDetails = (tMap.keyboard && tMap.keyboard.details) || null;

        // GPU lista (hw.gpu + auto_gpu.all_adapters + auto_gpu.gpu_name), bez Basic Display / duplikata
        const gpuRows = [];
        const seenGpu = {};
        function addGpu(rawName, vramRaw) {
            let name = String(rawName || '').trim();
            if (!name) return;
            name = name.replace(/\s*\([^)]*(?:drv|driver|err|驱动)[^)]*\)\s*$/i, '').trim();
            name = cleanLabelVal(name);
            if (!name || isIgnoredGpu(name)) return;
            const integrated = isIntegratedGpu(name);
            const shortName = formatGpuShort(name, integrated);
            if (!shortName) return;
            const label = integrated ? 'iGPU' : 'dGPU';
            const dedupKey = label + ':' + shortName.toLowerCase();
            if (seenGpu[dedupKey]) return;
            seenGpu[dedupKey] = true;
            let val = shortName;
            if (!integrated) {
                const mem = formatVramGb(vramRaw);
                if (mem) val += ' ' + mem;
            }
            gpuRows.push([label, val]);
        }

        if (hwMerged.gpu || hwMerged.gpu_primary) {
            addGpu(hwMerged.gpu || hwMerged.gpu_primary, hwMerged.gpu_vram || hwMerged.gpu_primary_vram || (autoGpu && autoGpu.vram_mb));
        }
        if (hwMerged.gpu_secondary) {
            addGpu(hwMerged.gpu_secondary, hwMerged.gpu_secondary_vram);
        }
        if (autoGpu && typeof autoGpu.all_adapters === 'string' && autoGpu.all_adapters.trim()) {
            const parts = autoGpu.all_adapters.split('|');
            const primaryGpuName = String(autoGpu.gpu_name || '').toLowerCase().trim();
            for (let i = 0; i < parts.length; i++) {
                const rawPart = parts[i].trim();
                const isPrimary = primaryGpuName && rawPart.toLowerCase().indexOf(primaryGpuName) >= 0;
                addGpu(rawPart, isPrimary ? autoGpu.vram_mb : null);
            }
        }
        if (autoGpu && autoGpu.gpu_name) {
            addGpu(autoGpu.gpu_name, autoGpu.vram_mb);
        }

        // Specifikacije uparene kao na 2-kolonskoj nalepnici (levo CPU/RAM/Disk, desno GPU/Ekran/Baterija)
        const leftRows = [];
        const cpuVal = formatCpuShort(hwMerged.cpu || hwMerged.cpu_model);
        if (cpuVal) leftRows.push(['CPU', cpuVal]);
        const ramVal = formatRamShort(hwMerged, autoRam);
        if (ramVal) leftRows.push(['RAM', ramVal]);
        const diskVal = formatDiskShort(hwMerged, autoDisk);
        if (diskVal) leftRows.push(['Disk', diskVal]);

        const rightRows = gpuRows.slice(0, 2);
        const dispVal = formatDisplayShort(hwMerged);
        if (dispVal) rightRows.push(['Ekran', dispVal]);
        const batVal = formatBatteryShort(hwMerged, autoBat);
        if (batVal) rightRows.push(['Baterija', batVal]);

        const rows = [];
        const maxLen = Math.max(leftRows.length, rightRows.length);
        for (let i = 0; i < maxLen; i++) {
            if (i < leftRows.length) rows.push(leftRows[i]);
            if (i < rightRows.length) rows.push(rightRows[i]);
        }

        // Periferije (bez Bluetooth-a)
        const peripherals = [];
        const seenPer = {};
        function addPer(label) {
            const clean = shortenPeripheralLabel(label);
            if (!clean) return;
            const key = clean.toLowerCase();
            if (seenPer[key]) return;
            seenPer[key] = true;
            peripherals.push(clean);
        }

        if (pickBool('ir_camera')) addPer('IR kamera');
        if (pickBool('fingerprint')) addPer('Otisak prsta');
        if (pickBool('touchscreen')) addPer('Touchscreen');
        if (pickBool('wwan')) addPer('4G LTE');
        if (pickBool('esim')) addPer('eSIM');
        if (pickBool('smart_card')) addPer('SmartCard');
        if (pickBool('nfc')) addPer('NFC');

        const backlitRaw = hwMerged.backlit_keyboard;
        if (backlitRaw === true) {
            addPer('Svetleća tastatura');
        } else if (typeof backlitRaw === 'string') {
            const bl = backlitRaw.trim().toLowerCase();
            const isNeg = bl.indexOf('nije') >= 0 || bl.indexOf('bez') >= 0 || bl.indexOf('standard') >= 0 || bl === 'false' || bl === 'ne' || bl === 'no';
            const isPos = bl === 'true' || bl === 'da' || bl === 'yes' || bl.indexOf('svetle') >= 0 || bl.indexOf('backlit') >= 0 || bl.indexOf('pozadinsko') >= 0 || bl.indexOf('potvrđeno') >= 0;
            if (isPos && !isNeg) addPer('Svetleća tastatura');
        }

        if (kbDetails) {
            const bp = kbDetails.backlight_passed;
            if (bp === true || bp === 'true' || bp === 'PASS' || bp === 'pass') {
                addPer('Svetleća tastatura');
            }
        }

        for (let s = 0; s < sources.length; s++) {
            const plist = sources[s].peripherals;
            if (Array.isArray(plist)) {
                for (let i = 0; i < plist.length; i++) addPer(plist[i]);
            }
        }

        if (hwt && Array.isArray(hwt.tests)) {
            for (let i = 0; i < hwt.tests.length; i++) {
                const t = hwt.tests[i] || {};
                const st = String(t.status || t.result || '').toUpperCase();
                if (st !== 'PASS' && st !== 'PASSED' && st !== 'OK') continue;
                const tid = String(t.id || t.name || '').toLowerCase();
                if (tid.indexOf('fingerprint') >= 0) addPer('Otisak prsta');
                else if (tid.indexOf('touchscreen') >= 0) addPer('Touchscreen');
                else if (tid.indexOf('ir_camera') >= 0) addPer('IR kamera');
                else if (tid.indexOf('smart_card') >= 0 || tid.indexOf('smartcard') >= 0) addPer('SmartCard');
                else if (tid.indexOf('nfc') >= 0) addPer('NFC');
                else if (tid.indexOf('wwan') >= 0 || tid.indexOf('lte') >= 0) addPer('4G LTE');
                else if (tid.indexOf('esim') >= 0) addPer('eSIM');
            }
        }

        return {
            rows: rows,
            peripherals: peripherals.slice(0, 12),
            needsReportHydration: !hwt || gpuRows.length === 0 || !batVal
        };
    }

    function buildLabelSpecsCardInnerHtml(d, reportOverride) {
        const WIS = getWIS();
        const spec = extractLabelSpecsAndPeripherals(d, reportOverride || reportCacheByDev[currentDevKey] || null);
        const gridHtml = spec.rows.length > 0
            ? '<div class="label-spec-grid">' + spec.rows.map(function (pair) {
                return '<div class="label-spec-cell">' +
                    '<div class="label-spec-key">' + WIS.escapeHtml(pair[0]) + '</div>' +
                    '<div class="label-spec-val">' + WIS.escapeHtml(pair[1]) + '</div>' +
                '</div>';
            }).join('') + '</div>'
            : '<div class="text-muted" style="font-size:0.82rem;">Specifikacije još nisu dostupne.</div>';

        const perHtml = spec.peripherals.length > 0
            ? '<div class="label-peripherals-list">' + spec.peripherals.map(function (p) {
                return '<span class="label-peripheral-pill">' + WIS.escapeHtml(p) + '</span>';
            }).join('') + '</div>'
            : '<div class="text-muted" style="font-size:0.8rem;">Nema dodatnih periferija</div>';

        return '<div class="panel-header">' +
                '<span class="panel-title">' + WIS.icon('cpu', 15) + '<span>Specifikacije &amp; Periferije</span></span>' +
                '<span class="badge badge-neutral">Kao na nalepnici</span>' +
            '</div>' +
            '<div class="panel-body">' +
                gridHtml +
                '<div class="label-peripherals-wrap">' +
                    '<div class="label-peripherals-title">Periferije</div>' +
                    perHtml +
                '</div>' +
            '</div>';
    }

    function maybeHydrateOverviewSpecsFromReport(devKey, d) {
        const WIS = getWIS();
        if (!devKey) return;
        const cached = reportCacheByDev[devKey] || null;
        const spec = extractLabelSpecsAndPeripherals(d, cached);
        if (!spec.needsReportHydration || cached || reportFetchInFlight[devKey]) return;
        reportFetchInFlight[devKey] = true;
        WIS.api('/api/devices/' + encodeURIComponent(devKey) + '/report').then(function (res) {
            if (!res.ok) return null;
            return res.json();
        }).then(function (repData) {
            delete reportFetchInFlight[devKey];
            if (!repData) return;
            reportCacheByDev[devKey] = repData;
            if (!isOpen() || currentDevKey !== devKey) return;
            if (currentTab === 'overview') {
                updateHeader();
                updateStatusFooter();
                renderOverview();
            } else if (currentTab === 'monitor') {
                updateHeader();
                updateStatusFooter();
                updateMonitorInPlace();
            }
        }).catch(function () {
            delete reportFetchInFlight[devKey];
        });
    }

    function formatAutopilotCompact(d) {
        const safeD = d || {};
        const ap = safeD.autopilot || (safeD.latest_report && safeD.latest_report.autopilot) || {};
        const apStatus = ap.status || (safeD.hw && safeD.hw.autopilot_status) || '';
        const apVerdict = String(ap.binary_verdict || '').toUpperCase();
        const tenant = cleanLabelVal(ap.tenant_domain || ap.tenant || ap.assigned_device_name || '');

        if (ap.is_locked === true || apVerdict === 'IMA_AUTOPILOT' || apStatus === 'Autopilot') {
            return { state: 'yes', label: 'Ima', badgeClass: 'badge-danger', tenant: tenant };
        }
        if (apVerdict === 'NEMA_AUTOPILOT' || (apStatus === 'Clean' && ap.confirmed_free === true)) {
            return { state: 'no', label: 'Nema', badgeClass: 'badge-success', tenant: '' };
        }
        if (apStatus === 'AadMdm') {
            return { state: 'warn', label: 'AAD/MDM', badgeClass: 'badge-warning', tenant: tenant };
        }
        if (apVerdict === 'NIJE_PROVERENO' || ap.matrix_code) {
            return { state: 'warn', label: 'Nije provereno', badgeClass: 'badge-warning', tenant: '' };
        }
        return { state: 'unknown', label: 'N/A', badgeClass: 'badge-neutral', tenant: '' };
    }

    function summarizeHwTests(d, reportOverride) {
        const safeD = d || {};
        const rep = reportOverride || (currentDevKey && reportCacheByDev[currentDevKey]) || null;
        const hwt = (rep && rep.hwtest)
            ? rep.hwtest
            : ((safeD.latest_report && safeD.latest_report.hwtest)
                ? safeD.latest_report.hwtest
                : (safeD.hwtest || null));
        const rawTests = normalizeHwTests({ hwtest: hwt });

        const items = [];
        let passed = 0;
        let failed = 0;
        let warnings = 0;
        let skipped = 0;
        let na = 0;

        for (let i = 0; i < rawTests.length; i++) {
            const t = rawTests[i] || {};
            const title = t.title || t.name || t.id || 'Test';
            const status = String(t.status || t.result || 'SKIP').toUpperCase();
            const detail = t.metric_summary || t.reason || t.detail || t.message || t.value || '';
            const isWarn = Boolean(t.warning) || status === 'WARN' || status === 'WARNING';
            const isNA = status === 'NOTAPPLICABLE' || status === 'NOT_APPLICABLE' || status === 'NA' || status === 'N/A';
            const isPass = status === 'PASS' || status === 'PASSED' || status === 'OK';
            const isFail = status === 'FAIL' || status === 'FAILED' || status === 'ERROR';
            const isSkip = status === 'SKIP' || status === 'SKIPPED';

            if (isNA) na += 1;
            else if (isPass) passed += 1;
            else if (isFail) failed += 1;
            else if (isSkip) skipped += 1;
            if (isWarn && !isNA) warnings += 1;

            items.push({
                id: t.id || '',
                title: title,
                status: isNA ? 'N/A' : status,
                detail: detail,
                warning: isWarn,
                isNA: isNA,
                badgeClass: isNA ? 'badge-neutral' : (isFail ? 'badge-danger' : (isPass && !isWarn ? 'badge-success' : 'badge-warning'))
            });
        }

        let total = rawTests.length - na;
        if (rawTests.length === 0 && hwt && hwt.summary && typeof hwt.summary === 'object') {
            passed = Number(hwt.summary.pass) || 0;
            failed = Number(hwt.summary.fail) || 0;
            warnings = Number(hwt.summary.warnings) || 0;
            skipped = Number(hwt.summary.skip) || 0;
            na = Number(hwt.summary.na) || 0;
            total = passed + failed + skipped;
        }

        const badgeClass = total === 0
            ? 'badge-neutral'
            : (failed > 0 ? 'badge-danger' : (passed === total && warnings === 0 ? 'badge-success' : 'badge-warning'));

        return {
            passed: passed,
            total: total,
            failed: failed,
            warnings: warnings,
            skipped: skipped,
            na: na,
            badgeClass: badgeClass,
            items: items
        };
    }

    function summarizeApps(d, reportOverride) {
        const safeD = d || {};
        const rep = reportOverride || (currentDevKey && reportCacheByDev[currentDevKey]) || null;
        const merged = Object.assign(
            {},
            (safeD.apps && typeof safeD.apps === 'object') ? safeD.apps : {},
            (safeD.latest_report && safeD.latest_report.apps && typeof safeD.latest_report.apps === 'object') ? safeD.latest_report.apps : {},
            (rep && rep.apps && typeof rep.apps === 'object') ? rep.apps : {}
        );
        const keys = Object.keys(merged);
        const items = [];
        let passed = 0;
        let failed = 0;
        let warnings = 0;

        for (let i = 0; i < keys.length; i++) {
            const name = keys[i];
            const rawSt = String(merged[name] || 'Pending');
            const up = rawSt.toUpperCase();
            const isPass = up === 'OK' || up === 'COMPLETED' || up === 'PASS' || up === 'PASSED' || up === 'INSTALLED' || up === 'DONE' || up === 'SUCCESS';
            const isFail = up === 'FAIL' || up === 'FAILED' || up === 'ERROR';
            const isWarn = up === 'WARN' || up === 'WARNING' || up === 'SKIPPED';

            if (isPass) passed += 1;
            else if (isFail) failed += 1;
            else if (isWarn) warnings += 1;

            items.push({
                name: name,
                status: rawSt,
                badgeClass: isPass ? 'badge-success' : (isFail ? 'badge-danger' : (isWarn ? 'badge-warning' : 'badge-neutral'))
            });
        }

        const total = keys.length;
        const badgeClass = total === 0
            ? 'badge-neutral'
            : (failed > 0 ? 'badge-danger' : (passed === total && warnings === 0 ? 'badge-success' : 'badge-warning'));

        return {
            passed: passed,
            total: total,
            failed: failed,
            warnings: warnings,
            badgeClass: badgeClass,
            items: items
        };
    }

    function buildOverviewChecksCardHtml(d) {
        const WIS = getWIS();
        const apInfo = formatAutopilotCompact(d);
        const testsSum = summarizeHwTests(d, null);
        const appsSum = summarizeApps(d, null);
        const testsLabel = testsSum.total > 0 ? (testsSum.passed + '/' + testsSum.total) : 'N/A';
        const appsLabel = appsSum.total > 0 ? (appsSum.passed + '/' + appsSum.total) : 'N/A';

        return '<div class="panel-body overview-checks-body">' +
            '<div class="overview-ap-row">' +
                '<span class="overview-ap-label">' + WIS.icon('shield', 14) + '<span>Autopilot</span></span>' +
                '<span class="overview-ap-val">' +
                    '<span class="badge ' + apInfo.badgeClass + '">' + WIS.escapeHtml(apInfo.label) + '</span>' +
                    (apInfo.tenant
                        ? '<span class="overview-ap-tenant mono" title="' + WIS.escapeHtml(apInfo.tenant) + '">' + WIS.escapeHtml(apInfo.tenant) + '</span>'
                        : '') +
                '</span>' +
            '</div>' +
            '<div class="overview-count-grid">' +
                '<button type="button" id="ck-btn-open-tests" class="overview-count-btn" data-open-detail="tests">' +
                    '<span class="overview-count-left">' + WIS.icon('checkCircle', 14) + '<span>Testovi</span></span>' +
                    '<span class="overview-count-right">' +
                        '<span class="badge ' + testsSum.badgeClass + ' mono tabular-nums">' + WIS.escapeHtml(testsLabel) + '</span>' +
                        WIS.icon('chevronRight', 14) +
                    '</span>' +
                '</button>' +
                '<button type="button" id="ck-btn-open-apps" class="overview-count-btn" data-open-detail="apps">' +
                    '<span class="overview-count-left">' + WIS.icon('layers', 14) + '<span>Programi</span></span>' +
                    '<span class="overview-count-right">' +
                        '<span class="badge ' + appsSum.badgeClass + ' mono tabular-nums">' + WIS.escapeHtml(appsLabel) + '</span>' +
                        WIS.icon('chevronRight', 14) +
                    '</span>' +
                '</button>' +
            '</div>' +
        '</div>';
    }

    function bindOverviewChecksClicks() {
        const tBtn = document.getElementById('ck-btn-open-tests');
        if (tBtn) {
            tBtn.addEventListener('click', function () {
                overviewDetailView = 'tests';
                renderOverview();
            });
        }
        const aBtn = document.getElementById('ck-btn-open-apps');
        if (aBtn) {
            aBtn.addEventListener('click', function () {
                overviewDetailView = 'apps';
                renderOverview();
            });
        }
    }

    function renderOverviewDetail(kind) {
        const WIS = getWIS();
        const body = document.getElementById('cockpit-drawer-body');
        if (!body) return;
        const d = getActiveDevice();

        let title = '';
        let badgesHtml = '';
        let listHtml = '';

        if (kind === 'tests') {
            const sum = summarizeHwTests(d, null);
            title = 'Testovi (' + (sum.total > 0 ? (sum.passed + '/' + sum.total) : 'N/A') + ')';
            const bParts = [];
            bParts.push('<span class="badge badge-success mono">PASS ' + sum.passed + '</span>');
            if (sum.warnings > 0) bParts.push('<span class="badge badge-warning mono">WARN ' + sum.warnings + '</span>');
            if (sum.failed > 0) bParts.push('<span class="badge badge-danger mono">FAIL ' + sum.failed + '</span>');
            if (sum.na > 0) bParts.push('<span class="badge badge-neutral mono">N/A ' + sum.na + '</span>');
            badgesHtml = bParts.join(' ');

            const ordered = sum.items.filter(function (x) { return !x.isNA; })
                .concat(sum.items.filter(function (x) { return x.isNA; }));
            listHtml = ordered.length > 0
                ? '<div class="detail-list">' + ordered.map(function (t) {
                    return '<div class="detail-row">' +
                        '<div class="detail-row-main">' +
                            '<div class="detail-row-title">' + WIS.escapeHtml(t.title) + '</div>' +
                            (t.detail ? '<div class="detail-row-sub">' + WIS.escapeHtml(t.detail) + '</div>' : '') +
                        '</div>' +
                        '<span class="badge ' + t.badgeClass + ' mono" style="flex-shrink:0;">' + WIS.escapeHtml(t.status) + '</span>' +
                    '</div>';
                }).join('') + '</div>'
                : '<div class="text-muted" style="font-size:0.84rem;">Nema zabeleženih testova za ovaj uređaj.</div>';
        } else {
            const sum = summarizeApps(d, null);
            title = 'Programi (' + (sum.total > 0 ? (sum.passed + '/' + sum.total) : 'N/A') + ')';
            const bParts = [];
            bParts.push('<span class="badge badge-success mono">OK ' + sum.passed + '</span>');
            if (sum.warnings > 0) bParts.push('<span class="badge badge-warning mono">WARN ' + sum.warnings + '</span>');
            if (sum.failed > 0) bParts.push('<span class="badge badge-danger mono">FAIL ' + sum.failed + '</span>');
            badgesHtml = bParts.join(' ');

            listHtml = sum.items.length > 0
                ? '<div class="detail-list">' + sum.items.map(function (a) {
                    return '<div class="detail-row">' +
                        '<div class="detail-row-main">' +
                            '<div class="detail-row-title">' + WIS.escapeHtml(a.name) + '</div>' +
                        '</div>' +
                        '<span class="badge ' + a.badgeClass + ' mono" style="flex-shrink:0;">' + WIS.escapeHtml(a.status) + '</span>' +
                    '</div>';
                }).join('') + '</div>'
                : '<div class="text-muted" style="font-size:0.84rem;">Nema evidentiranih programa za ovaj uređaj.</div>';
        }

        body.innerHTML =
            '<div id="ck-detail-panel" class="panel">' +
                '<div class="panel-header detail-panel-head">' +
                    '<div style="display:flex; align-items:center; gap:8px; min-width:0;">' +
                        '<button type="button" id="ck-detail-back-btn" class="btn btn-secondary btn-sm">' +
                            WIS.icon('chevronLeft', 14) +
                            '<span>Nazad</span>' +
                        '</button>' +
                        '<span class="panel-title">' + WIS.icon(kind === 'tests' ? 'checkCircle' : 'layers', 15) + '<span>' + WIS.escapeHtml(title) + '</span></span>' +
                    '</div>' +
                    '<div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center;">' + badgesHtml + '</div>' +
                '</div>' +
                '<div class="panel-body">' + listHtml + '</div>' +
            '</div>';

        const backBtn = document.getElementById('ck-detail-back-btn');
        if (backBtn) {
            backBtn.addEventListener('click', function () {
                overviewDetailView = null;
                renderOverview();
            });
        }
    }

    function renderOverview() {
        const WIS = getWIS();
        const body = document.getElementById('cockpit-drawer-body');
        if (!body) return;
        const d = getActiveDevice();

        if (overviewDetailView === 'tests' || overviewDetailView === 'apps') {
            renderOverviewDetail(overviewDetailView);
            maybeHydrateOverviewSpecsFromReport(currentDevKey, d);
            return;
        }

        maybeHydrateOverviewSpecsFromReport(currentDevKey, d);
        const isWaitingInitial = !d && Boolean(currentDevKey && reportFetchInFlight[currentDevKey]);
        const specsInner = isWaitingInitial
            ? '<div class="panel-header"><span class="panel-title">' + WIS.icon('cpu', 15) + '<span>Specifikacije &amp; Periferije</span></span><span class="badge badge-neutral">Učitavanje...</span></div><div class="panel-body"><div class="skeleton" style="height:120px;"></div></div>'
            : buildLabelSpecsCardInnerHtml(d, null);

        body.innerHTML =
            '<div id="ck-label-specs-card" class="panel label-specs-card">' +
                specsInner +
            '</div>' +

            '<div id="ck-summary-checks-card" class="panel">' +
                buildOverviewChecksCardHtml(d) +
            '</div>' +
            buildQrPanelHtml(currentDevKey, d, 'ck-ov-qr-copy-btn', { collapsible: true });

        bindOverviewChecksClicks();

        const qrOvCopy = document.getElementById('ck-ov-qr-copy-btn');
        if (qrOvCopy) {
            qrOvCopy.addEventListener('click', function () {
                WIS.copyText(WIS.getDeviceQrUrl(d || currentDevKey, 'karton'), 'QR link uređaja');
            });
        }
    }

    function updateOverviewInPlace() {
        const d = getActiveDevice();
        if (!d) return;
        if (overviewDetailView === 'tests' || overviewDetailView === 'apps') {
            renderOverviewDetail(overviewDetailView);
            return;
        }
        const specCard = document.getElementById('ck-label-specs-card');
        if (specCard) {
            const cachedRep = reportCacheByDev[currentDevKey] || null;
            specCard.innerHTML = buildLabelSpecsCardInnerHtml(d, cachedRep);
        }
        const checksCard = document.getElementById('ck-summary-checks-card');
        if (checksCard) {
            checksCard.innerHTML = buildOverviewChecksCardHtml(d);
            bindOverviewChecksClicks();
        }
    }

    // =========================================================================
    // TAB 2: MONITOR (1 Hz prenos ekrana + merači telemetrije)
    // =========================================================================
    function renderMonitor() {
        const WIS = getWIS();
        const body = document.getElementById('cockpit-drawer-body');
        if (!body) return;
        const d = getActiveDevice();
        const m = extractOverviewMetrics(d);

        const tempBarClass = m.tempNum === null ? '' : (m.tempNum > 80 ? 'is-danger' : (m.tempNum > 70 ? 'is-warning' : 'is-success'));
        const smartBarClass = m.ssdPct === null ? '' : (m.ssdPct < 50 ? 'is-danger' : (m.ssdPct < 80 ? 'is-warning' : 'is-success'));
        const ramBarClass = m.ramPct === null ? '' : (m.ramPct > 90 ? 'is-danger' : (m.ramPct > 75 ? 'is-warning' : ''));

        body.innerHTML =
            '<div class="mirror-frame">' +
                '<div class="mirror-topbar">' +
                    '<div style="display:flex; align-items:center; gap:8px;">' +
                        '<span id="ck-mirror-badge" class="badge badge-neutral">Standby</span>' +
                        '<span id="ck-mirror-meta" class="mono text-muted" style="font-size:0.74rem;">1 Hz prenos</span>' +
                    '</div>' +
                    '<button type="button" class="btn btn-secondary btn-sm" id="ck-btn-fullscreen">' +
                        WIS.icon('fullscreen', 14) +
                        '<span>Fullscreen</span>' +
                    '</button>' +
                '</div>' +
                '<div class="mirror-viewport">' +
                    '<img id="ck-mirror-img" alt="Ekran radne stanice" style="display:none;">' +
                    '<div id="ck-mirror-standby" class="mirror-standby">' +
                        WIS.icon('fleet', 28) +
                        '<span>Čeka se aktivan 1 Hz prenos ekrana sa klijenta</span>' +
                    '</div>' +
                '</div>' +
            '</div>' +

            '<div class="gauge-grid">' +
                '<div class="gauge-card">' +
                    '<div class="gauge-header"><span>' + WIS.icon('cpu', 13) + ' CPU opterećenje</span><span id="ck-g-cpu-val" class="gauge-value tabular-nums">' + (m.cpuPct !== null ? Math.round(m.cpuPct) + '%' : 'N/A') + '</span></div>' +
                    '<div class="progress-track"><div id="ck-g-cpu-bar" class="progress-fill" style="width:' + (m.cpuPct !== null ? m.cpuPct : 0) + '%;"></div></div>' +
                    '<div id="ck-g-cpu-name" class="text-muted truncate" style="font-size:0.74rem; margin-top:6px;" title="' + WIS.escapeHtml(m.cpuName) + '">' + WIS.escapeHtml(m.cpuName) + '</div>' +
                '</div>' +
                '<div class="gauge-card">' +
                    '<div class="gauge-header"><span>' + WIS.icon('thermometer', 13) + ' Termika CPU</span><span id="ck-g-temp-val" class="gauge-value tabular-nums">' + (m.tempNum !== null ? m.tempNum + ' °C' : '-- °C') + '</span></div>' +
                    '<div class="progress-track"><div id="ck-g-temp-bar" class="progress-fill ' + tempBarClass + '" style="width:' + (m.tempNum !== null ? Math.min(100, Math.max(0, m.tempNum)) : 0) + '%;"></div></div>' +
                    '<div id="ck-g-temp-sub" class="text-muted" style="font-size:0.74rem; margin-top:6px;">' + (m.tempSubNote || (m.tempNum !== null ? (m.tempNum > 80 ? 'Visoka temperatura' : 'Senzor aktivan') : 'N/A')) + '</div>' +
                '</div>' +
                '<div class="gauge-card">' +
                    '<div class="gauge-header"><span>' + WIS.icon('layers', 13) + ' RAM zauzeće</span><span id="ck-g-ram-val" class="gauge-value tabular-nums">' + (m.ramPct !== null ? Math.round(m.ramPct) + '%' : 'N/A') + '</span></div>' +
                    '<div class="progress-track"><div id="ck-g-ram-bar" class="progress-fill ' + ramBarClass + '" style="width:' + (m.ramPct !== null ? m.ramPct : 0) + '%;"></div></div>' +
                    '<div id="ck-g-ram-sub" class="text-muted mono" style="font-size:0.74rem; margin-top:6px;">' + WIS.escapeHtml(m.ramText) + '</div>' +
                '</div>' +
                '<div class="gauge-card">' +
                    '<div class="gauge-header"><span>' + WIS.icon('harddrive', 13) + ' NVMe SMART</span><span id="ck-g-smart-val" class="gauge-value tabular-nums">' + (m.ssdPct !== null ? m.ssdPct + '%' : 'N/A') + '</span></div>' +
                    '<div class="progress-track"><div id="ck-g-smart-bar" class="progress-fill ' + smartBarClass + '" style="width:' + (m.ssdPct !== null ? m.ssdPct : 0) + '%;"></div></div>' +
                    '<div id="ck-g-smart-sub" class="text-muted" style="font-size:0.74rem; margin-top:6px;">' + WIS.escapeHtml(m.smartCat) + (m.diskTemp !== null ? ' · ' + m.diskTemp + ' °C' : '') + '</div>' +
                '</div>' +
            '</div>';

        const fsBtn = document.getElementById('ck-btn-fullscreen');
        if (fsBtn) {
            fsBtn.addEventListener('click', function () {
                if (!lastMirrorUrl) {
                    WIS.showToast('Nema aktivnog kadra za prikaz preko celog ekrana.', 'info');
                    return;
                }
                WIS.openFullscreenScreen(getDeviceTitle(currentDevKey, d), lastMirrorUrl, lastMirrorMeta || '1 Hz Live');
            });
        }

        startMirrorPolling();
        maybeHydrateOverviewSpecsFromReport(currentDevKey, d);
    }

    function updateMonitorInPlace() {
        const d = getActiveDevice();
        if (!d || !document.getElementById('ck-g-cpu-val')) return;
        const m = extractOverviewMetrics(d);

        const cpuV = document.getElementById('ck-g-cpu-val');
        if (cpuV) cpuV.textContent = m.cpuPct !== null ? Math.round(m.cpuPct) + '%' : 'N/A';
        const cpuB = document.getElementById('ck-g-cpu-bar');
        if (cpuB) cpuB.style.width = (m.cpuPct !== null ? m.cpuPct : 0) + '%';
        const cpuN = document.getElementById('ck-g-cpu-name');
        if (cpuN) {
            cpuN.textContent = m.cpuName;
            cpuN.setAttribute('title', m.cpuName);
        }

        const tempV = document.getElementById('ck-g-temp-val');
        if (tempV) tempV.textContent = m.tempNum !== null ? m.tempNum + ' °C' : '-- °C';
        const tempB = document.getElementById('ck-g-temp-bar');
        if (tempB) {
            tempB.style.width = (m.tempNum !== null ? Math.min(100, Math.max(0, m.tempNum)) : 0) + '%';
            tempB.className = 'progress-fill ' + (m.tempNum === null ? '' : (m.tempNum > 80 ? 'is-danger' : (m.tempNum > 70 ? 'is-warning' : 'is-success')));
        }
        const tempS = document.getElementById('ck-g-temp-sub');
        if (tempS) tempS.textContent = m.tempSubNote || (m.tempNum !== null ? (m.tempNum > 80 ? 'Visoka temperatura' : 'Senzor aktivan') : 'N/A');

        const ramV = document.getElementById('ck-g-ram-val');
        if (ramV) ramV.textContent = m.ramPct !== null ? Math.round(m.ramPct) + '%' : 'N/A';
        const ramB = document.getElementById('ck-g-ram-bar');
        if (ramB) {
            ramB.style.width = (m.ramPct !== null ? m.ramPct : 0) + '%';
            ramB.className = 'progress-fill ' + (m.ramPct === null ? '' : (m.ramPct > 90 ? 'is-danger' : (m.ramPct > 75 ? 'is-warning' : '')));
        }
        const ramS = document.getElementById('ck-g-ram-sub');
        if (ramS) ramS.textContent = m.ramText;

        const smV = document.getElementById('ck-g-smart-val');
        if (smV) smV.textContent = m.ssdPct !== null ? m.ssdPct + '%' : 'N/A';
        const smB = document.getElementById('ck-g-smart-bar');
        if (smB) {
            smB.style.width = (m.ssdPct !== null ? m.ssdPct : 0) + '%';
            smB.className = 'progress-fill ' + (m.ssdPct === null ? '' : (m.ssdPct < 50 ? 'is-danger' : (m.ssdPct < 80 ? 'is-warning' : 'is-success')));
        }
        const smS = document.getElementById('ck-g-smart-sub');
        if (smS) smS.textContent = m.smartCat + (m.diskTemp !== null ? ' · ' + m.diskTemp + ' °C' : '');
    }

    function pollMirrorFrame() {
        if (!isOpen() || currentTab !== 'monitor' || !currentDevKey) {
            stopMirror();
            return;
        }
        if (isPollingFrame) return;
        isPollingFrame = true;
        const devKey = currentDevKey;
        const frameUrl = '/api/devices/' + encodeURIComponent(devKey) + '/screen-frame.jpg?t=' + Date.now();
        const probe = new Image();

        probe.onload = function () {
            isPollingFrame = false;
            if (!isOpen() || currentTab !== 'monitor' || currentDevKey !== devKey) return;

            const img = document.getElementById('ck-mirror-img');
            const standby = document.getElementById('ck-mirror-standby');
            const badge = document.getElementById('ck-mirror-badge');
            const metaEl = document.getElementById('ck-mirror-meta');

            const nowStr = new Date().toTimeString().substring(0, 8);
            const resStr = (probe.naturalWidth && probe.naturalHeight) ? (probe.naturalWidth + 'x' + probe.naturalHeight) : '';
            lastMirrorUrl = frameUrl;
            lastMirrorMeta = (resStr ? resStr + ' · ' : '') + nowStr + ' [1 Hz LIVE]';

            if (img) {
                img.src = frameUrl;
                img.style.display = 'block';
            }
            if (standby) standby.style.display = 'none';
            if (badge) {
                badge.className = 'badge badge-success';
                badge.textContent = '1 Hz LIVE';
            }
            if (metaEl) metaEl.textContent = lastMirrorMeta;

            // Ažuriraj i fullscreen modal ako je otvoren
            const fsModal = document.getElementById('screen-fullscreen-modal');
            if (fsModal && fsModal.classList.contains('open')) {
                const fsImg = document.getElementById('screen-fullscreen-img');
                const fsMeta = document.getElementById('screen-fullscreen-meta');
                if (fsImg) fsImg.src = frameUrl;
                if (fsMeta) fsMeta.textContent = lastMirrorMeta;
            }
        };

        probe.onerror = function () {
            isPollingFrame = false;
            if (!isOpen() || currentTab !== 'monitor' || currentDevKey !== devKey) return;
            const img = document.getElementById('ck-mirror-img');
            const standby = document.getElementById('ck-mirror-standby');
            const badge = document.getElementById('ck-mirror-badge');
            const metaEl = document.getElementById('ck-mirror-meta');
            if (img) img.style.display = 'none';
            if (standby) standby.style.display = 'flex';
            if (badge) {
                badge.className = 'badge badge-neutral';
                badge.textContent = 'Standby';
            }
            if (metaEl) metaEl.textContent = 'Čeka se klijentski strim';
        };

        probe.src = frameUrl;
    }

    function startMirrorPolling() {
        stopMirror();
        lastMirrorUrl = '';
        lastMirrorMeta = '';
        pollMirrorFrame();
        mirrorTimer = window.setInterval(pollMirrorFrame, 1000);
    }

    // =========================================================================
    // TAB 2: LIVE LOG TERMINAL (SSE)
    // =========================================================================
    function detectLogLevel(line) {
        const up = String(line || '').toUpperCase();
        if (up.includes('[CRITICAL]') || up.includes('CRITICAL:') || up.includes('[FATAL]')) return 'CRITICAL';
        if (up.includes('[ERROR]') || up.includes('ERROR:') || up.includes('[FAIL]')) return 'ERROR';
        if (up.includes('[WARNING]') || up.includes('[WARN]') || up.includes('WARN:')) return 'WARN';
        if (up.includes('[SUCCESS]') || up.includes('SUCCESS:') || up.includes('[OK]')) return 'SUCCESS';
        if (up.includes('[DEBUG]')) return 'DEBUG';
        return 'INFO';
    }

    function renderLogLines() {
        const WIS = getWIS();
        const term = document.getElementById('ck-log-terminal');
        const countEl = document.getElementById('ck-log-count');
        if (!term) return;

        const q = logQuery.trim().toLowerCase();
        const filtered = logLines.filter(function (line) {
            const lvl = detectLogLevel(line);
            if (logLevel === 'ERROR' && lvl !== 'ERROR' && lvl !== 'CRITICAL') return false;
            if (logLevel === 'WARN' && lvl !== 'WARN' && lvl !== 'ERROR' && lvl !== 'CRITICAL') return false;
            if (logLevel === 'INFO' && lvl === 'DEBUG') return false;
            if (q && !String(line).toLowerCase().includes(q)) return false;
            return true;
        });

        if (countEl) countEl.textContent = filtered.length + ' / ' + logLines.length;

        if (filtered.length === 0) {
            term.innerHTML = '<div class="log-line DEBUG">Nema linija loga za izabrani filter.</div>';
            return;
        }
        term.innerHTML = filtered.map(function (line) {
            const lvl = detectLogLevel(line);
            return '<div class="log-line ' + lvl + '">' + WIS.escapeHtml(line) + '</div>';
        }).join('');

        if (logAutoScroll) {
            term.scrollTop = term.scrollHeight;
        }
    }

    function appendLiveLogLine(line) {
        logLines.push(String(line));
        if (logLines.length > 2000) logLines.shift();
        renderLogLines();
    }

    async function renderLogs() {
        const WIS = getWIS();
        const body = document.getElementById('cockpit-drawer-body');
        if (!body) return;
        const devKey = currentDevKey;
        const dlUrl = '/api/devices/' + encodeURIComponent(devKey) + '/download';

        body.innerHTML =
            '<div class="section-toolbar" style="margin-bottom:10px;">' +
                '<div class="toolbar-group" style="flex:1; min-width:180px;">' +
                    '<label class="search-box" aria-label="Pretraži log">' +
                        '<span class="search-box-icon">' + WIS.icon('search', 14) + '</span>' +
                        '<input type="search" id="ck-log-search" class="input" placeholder="Pretraži u logu..." value="' + WIS.escapeHtml(logQuery) + '">' +
                    '</label>' +
                    '<div id="ck-log-levels" class="filter-chips">' +
                        ['ALL', 'INFO', 'WARN', 'ERROR'].map(function (lv) {
                            return '<button type="button" class="chip' + (logLevel === lv ? ' active' : '') + '" data-log-level="' + lv + '">' + lv + '</button>';
                        }).join('') +
                    '</div>' +
                '</div>' +
                '<div class="toolbar-group">' +
                    '<span id="ck-log-stream-badge" class="badge badge-neutral">Povezivanje...</span>' +
                    '<span id="ck-log-count" class="badge badge-neutral mono tabular-nums">0 / 0</span>' +
                    '<label class="checkbox-row" style="font-size:0.78rem;"><input type="checkbox" id="ck-log-autoscroll"' + (logAutoScroll ? ' checked' : '') + '><span>Auto-scroll</span></label>' +
                    '<a class="btn btn-secondary btn-sm" href="' + dlUrl + '" download>' + WIS.icon('download', 14) + '<span>Preuzmi Log</span></a>' +
                '</div>' +
            '</div>' +
            '<div id="ck-log-terminal" class="terminal-box" style="min-height:420px; max-height:calc(100vh - 240px);">' +
                '<div class="log-line DEBUG">Učitavam postojeće logove...</div>' +
            '</div>';

        const searchEl = document.getElementById('ck-log-search');
        if (searchEl) {
            searchEl.addEventListener('input', function () {
                logQuery = searchEl.value;
                renderLogLines();
            });
        }
        const levelsEl = document.getElementById('ck-log-levels');
        if (levelsEl) {
            levelsEl.addEventListener('click', function (ev) {
                const btn = ev.target.closest('[data-log-level]');
                if (!btn) return;
                logLevel = btn.getAttribute('data-log-level');
                const allBtns = levelsEl.querySelectorAll('[data-log-level]');
                for (let i = 0; i < allBtns.length; i++) {
                    allBtns[i].classList.toggle('active', allBtns[i].getAttribute('data-log-level') === logLevel);
                }
                renderLogLines();
            });
        }
        const autoEl = document.getElementById('ck-log-autoscroll');
        if (autoEl) {
            autoEl.addEventListener('change', function () {
                logAutoScroll = autoEl.checked;
                if (logAutoScroll) renderLogLines();
            });
        }

        logLines = [];
        try {
            const res = await WIS.api('/api/devices/' + encodeURIComponent(devKey) + '/logs');
            if (!isOpen() || currentTab !== 'logs' || currentDevKey !== devKey) return;
            if (res.ok) {
                const data = await res.json();
                logLines = Array.isArray(data) ? data.map(String) : [];
            }
        } catch (e) {}
        renderLogLines();

        closeLogStream();
        if (typeof window.EventSource !== 'function') return;
        const badge = document.getElementById('ck-log-stream-badge');
        try {
            const es = new window.EventSource('/api/stream/' + encodeURIComponent(devKey));
            logEventSource = es;
            es.onopen = function () {
                if (!isOpen() || currentTab !== 'logs' || currentDevKey !== devKey) {
                    es.close();
                    return;
                }
                if (badge) {
                    badge.className = 'badge badge-success';
                    badge.textContent = 'SSE Live';
                }
            };
            es.onmessage = function (ev) {
                if (!isOpen() || currentTab !== 'logs' || currentDevKey !== devKey) {
                    es.close();
                    return;
                }
                if (ev && ev.data) appendLiveLogLine(ev.data);
            };
            es.onerror = function () {
                if (badge && isOpen() && currentTab === 'logs') {
                    badge.className = 'badge badge-warning';
                    badge.textContent = 'SSE Prekid / Reconnect';
                }
            };
        } catch (err) {
            if (badge) {
                badge.className = 'badge badge-danger';
                badge.textContent = 'SSE nedostupan';
            }
        }
    }

    // =========================================================================
    // TAB 3: KOMANDE (svih 11 + ACK istorija)
    // =========================================================================
    async function sendDeviceCommand(item) {
        const WIS = getWIS();
        const devKey = currentDevKey;
        if (!devKey || !item) return;

        const params = {};
        if (item.paramType === 'phase') {
            params.phase = Math.max(2, Math.min(6, parseInt(cmdParamsState.jump_phase, 10) || 2));
        } else if (item.paramType === 'step_id') {
            const s = cmdParamsState.skip_step_id.trim();
            if (s) params.step_id = s;
        } else if (item.paramType === 'reason') {
            const r = cmdParamsState.unlock_reason.trim();
            if (r) params.reason = r;
        } else if (item.paramType === 'mode') {
            params.mode = cmdParamsState.payload_mode === 'full_restart' ? 'full_restart' : 'scripts_only';
        }

        const paramTxt = Object.keys(params).length > 0 ? '\nParametri: ' + JSON.stringify(params) : '';
        const ok = await WIS.confirmAction({
            title: item.label + ' (' + item.action + ')',
            message: 'Poslati komandu "' + item.action + '" na uređaj "' + devKey + '"?' + paramTxt,
            confirmLabel: item.danger ? 'Potvrdi prekid' : 'Pošalji',
            cancelLabel: 'Otkaži',
            variant: item.danger ? 'danger' : 'warning'
        });
        if (!ok) return;

        try {
            const res = await WIS.adminFetch('/api/devices/' + encodeURIComponent(devKey) + '/command', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: item.action, params: params })
            });
            const data = await res.json().catch(function () { return {}; });
            if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
            WIS.showToast('Komanda "' + item.action + '" je dodata u red čekanja.', 'success');
            loadCommandQueue();
        } catch (err) {
            if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                WIS.showToast('Slanje komande otkazano (Admin autorizacija).', 'warning');
            } else {
                WIS.showToast('Greška: ' + (err.message || err), 'error');
            }
        }
    }

    async function loadCommandQueue() {
        const WIS = getWIS();
        const wrap = document.getElementById('ck-cmd-history-wrap');
        if (!wrap || !currentDevKey) return;
        const devKey = currentDevKey;

        try {
            const res = await WIS.api('/api/devices/' + encodeURIComponent(devKey) + '/commands');
            if (!isOpen() || currentTab !== 'commands' || currentDevKey !== devKey) return;
            if (!res.ok) throw new Error('HTTP ' + res.status);
            const data = await res.json();
            const pending = Array.isArray(data.commands) ? data.commands : [];
            const executed = Array.isArray(data.executed_commands) ? data.executed_commands : [];

            const pendingHtml = pending.length === 0
                ? '<div class="text-muted" style="font-size:0.82rem;">Nema komandi na čekanju.</div>'
                : '<div class="table-wrap"><table class="data-table"><thead><tr><th>Komanda</th><th>Parametri</th><th>Kreirano</th><th>ID</th></tr></thead><tbody>' +
                    pending.map(function (c) {
                        return '<tr>' +
                            '<td data-label="Komanda" class="mono">' + WIS.escapeHtml(c.action || '-') + '</td>' +
                            '<td data-label="Parametri" class="mono text-muted" style="font-size:0.75rem;">' + WIS.escapeHtml(JSON.stringify(c.params || {})) + '</td>' +
                            '<td data-label="Kreirano" class="mono" style="font-size:0.75rem;">' + WIS.escapeHtml(WIS.formatDateTime(c.created_at)) + '</td>' +
                            '<td data-label="ID" class="mono text-muted" style="font-size:0.72rem;">' + WIS.escapeHtml(String(c.command_id || '').substring(0, 16)) + '</td>' +
                        '</tr>';
                    }).join('') +
                  '</tbody></table></div>';

            const execHtml = executed.length === 0
                ? '<div class="text-muted" style="font-size:0.82rem;">Nema evidentiranih ACK potvrda za ovaj uređaj.</div>'
                : '<div class="table-wrap"><table class="data-table"><thead><tr><th>Komanda</th><th>Status</th><th>Vreme</th><th>Detalj</th></tr></thead><tbody>' +
                    executed.slice().reverse().map(function (c) {
                        const st = String(c.status || 'ACK').toUpperCase();
                        const bCls = (st.includes('OK') || st.includes('SUCCESS') || st.includes('EXECUTED') || st.includes('DONE')) ? 'badge-success'
                            : (st.includes('FAIL') || st.includes('ERROR') || st.includes('REJECT') ? 'badge-danger' : 'badge-neutral');
                        const detail = c.message || c.detail || c.error || '';
                        return '<tr>' +
                            '<td data-label="Komanda" class="mono">' + WIS.escapeHtml(c.action || '-') + '</td>' +
                            '<td data-label="Status"><span class="badge ' + bCls + '">' + WIS.escapeHtml(st) + '</span></td>' +
                            '<td data-label="Vreme" class="mono" style="font-size:0.75rem;">' + WIS.escapeHtml(WIS.formatDateTime(c.applied_at || c.recorded_at || c.executed_at || c.completed_at || c.timestamp || c.created_at)) + '</td>' +
                            '<td data-label="Detalj" class="text-muted" style="font-size:0.78rem;">' + WIS.escapeHtml(detail || '-') + '</td>' +
                        '</tr>';
                    }).join('') +
                  '</tbody></table></div>';

            wrap.innerHTML =
                '<div style="margin-bottom:14px;">' +
                    '<div class="kv-label" style="margin-bottom:6px;">Na čekanju (' + pending.length + ')</div>' +
                    pendingHtml +
                '</div>' +
                '<div>' +
                    '<div class="kv-label" style="margin-bottom:6px;">Istorija izvršenih komandi / ACK (' + executed.length + ')</div>' +
                    execHtml +
                '</div>';
        } catch (err) {
            wrap.innerHTML = '<div class="callout callout-danger">' + WIS.icon('alert', 15) + '<span>Greška pri čitanju reda komandi: ' + WIS.escapeHtml(err.message || err) + '</span></div>';
        }
    }

    function renderCommands() {
        const WIS = getWIS();
        const body = document.getElementById('cockpit-drawer-body');
        if (!body) return;

        const groupsHtml = COMMAND_GROUPS.map(function (group) {
            const itemsHtml = group.items.map(function (item) {
                let paramCtrl = '';
                if (item.paramType === 'phase') {
                    paramCtrl = '<select class="select" id="ck-param-jump-phase" aria-label="Ciljna faza" style="width:auto; min-width:165px;">' +
                        [2, 3, 4, 5, 6].map(function (p) {
                            return '<option value="' + p + '"' + (String(p) === String(cmdParamsState.jump_phase) ? ' selected' : '') + '>' + WIS.escapeHtml(PHASE_NAMES[p]) + '</option>';
                        }).join('') +
                    '</select>';
                } else if (item.paramType === 'step_id') {
                    paramCtrl = '<input type="text" class="input mono" id="ck-param-step-id" placeholder="step_id (opciono)" value="' + WIS.escapeHtml(cmdParamsState.skip_step_id) + '" style="width:170px;">';
                } else if (item.paramType === 'reason') {
                    paramCtrl = '<input type="text" class="input" id="ck-param-unlock-reason" placeholder="Razlog (opciono)" value="' + WIS.escapeHtml(cmdParamsState.unlock_reason) + '" style="width:190px;">';
                } else if (item.paramType === 'mode') {
                    paramCtrl = '<select class="select" id="ck-param-payload-mode" aria-label="Režim" style="width:auto; min-width:155px;">' +
                        '<option value="scripts_only"' + (cmdParamsState.payload_mode === 'scripts_only' ? ' selected' : '') + '>scripts_only</option>' +
                        '<option value="full_restart"' + (cmdParamsState.payload_mode === 'full_restart' ? ' selected' : '') + '>full_restart</option>' +
                    '</select>';
                }

                const btnCls = item.variant === 'danger' ? 'btn-danger-solid'
                    : item.variant === 'primary' ? 'btn-primary'
                    : item.variant === 'warning' ? 'btn-warning'
                    : item.variant === 'violet' ? 'btn-violet'
                    : 'btn-secondary';

                return '<div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; padding:10px 0; border-bottom:1px solid var(--border-subtle);">' +
                    '<div style="flex:1; min-width:200px;">' +
                        '<div style="font-weight:600; color:var(--text-primary);">' + WIS.escapeHtml(item.label) + ' <span class="mono text-muted" style="font-size:0.74rem; font-weight:400;">' + WIS.escapeHtml(item.action) + '</span></div>' +
                        '<div class="text-muted" style="font-size:0.78rem; margin-top:2px;">' + WIS.escapeHtml(item.desc) + '</div>' +
                    '</div>' +
                    '<div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">' +
                        paramCtrl +
                        '<button type="button" class="btn ' + btnCls + ' btn-sm" data-ck-cmd="' + item.action + '">' +
                            WIS.icon(item.danger ? 'alert' : 'play', 13) +
                            '<span>Pošalji</span>' +
                        '</button>' +
                    '</div>' +
                '</div>';
            }).join('');

            return '<div class="panel" style="margin-bottom:14px;">' +
                '<div class="panel-header"><span class="panel-title">' + WIS.icon(group.icon, 15) + '<span>' + WIS.escapeHtml(group.title) + '</span></span></div>' +
                '<div class="panel-body" style="padding-top:4px; padding-bottom:4px;">' + itemsHtml + '</div>' +
            '</div>';
        }).join('');

        body.innerHTML =
            groupsHtml +
            '<div class="panel">' +
                '<div class="panel-header">' +
                    '<span class="panel-title">' + WIS.icon('history', 15) + '<span>Red čekanja i Istorija komandi (ACK)</span></span>' +
                    '<button type="button" class="btn btn-secondary btn-sm" id="ck-cmd-refresh-btn">' +
                        WIS.icon('refresh', 13) +
                        '<span>Osveži</span>' +
                    '</button>' +
                '</div>' +
                '<div class="panel-body" id="ck-cmd-history-wrap">' +
                    '<div class="skeleton" style="height:64px;"></div>' +
                '</div>' +
            '</div>';

        const jp = document.getElementById('ck-param-jump-phase');
        if (jp) jp.addEventListener('change', function () { cmdParamsState.jump_phase = jp.value; });
        const ss = document.getElementById('ck-param-step-id');
        if (ss) ss.addEventListener('input', function () { cmdParamsState.skip_step_id = ss.value; });
        const ur = document.getElementById('ck-param-unlock-reason');
        if (ur) ur.addEventListener('input', function () { cmdParamsState.unlock_reason = ur.value; });
        const pm = document.getElementById('ck-param-payload-mode');
        if (pm) pm.addEventListener('change', function () { cmdParamsState.payload_mode = pm.value; });

        const allItems = [];
        COMMAND_GROUPS.forEach(function (g) { g.items.forEach(function (i) { allItems.push(i); }); });
        const btns = body.querySelectorAll('[data-ck-cmd]');
        for (let i = 0; i < btns.length; i++) {
            btns[i].addEventListener('click', function () {
                const act = btns[i].getAttribute('data-ck-cmd');
                const found = allItems.find(function (x) { return x.action === act; });
                sendDeviceCommand(found);
            });
        }
        const refBtn = document.getElementById('ck-cmd-refresh-btn');
        if (refBtn) refBtn.addEventListener('click', loadCommandQueue);

        loadCommandQueue();
    }

    // =========================================================================
    // TAB 4: SERVISNI KARTON + PRINT/PDF + MARKDOWN/JSON
    // =========================================================================
    function normalizeHwTests(data) {
        const hwtest = data && data.hwtest;
        if (!hwtest || typeof hwtest !== 'object') return [];
        if (Array.isArray(hwtest.tests)) return hwtest.tests;
        if (Array.isArray(hwtest.results)) return hwtest.results;
        const rows = [];
        Object.keys(hwtest).forEach(function (k) {
            if (k === 'summary' || k === 'passed' || k === 'overall') return;
            const v = hwtest[k];
            if (v && typeof v === 'object' && ('status' in v || 'result' in v)) {
                rows.push(Object.assign({ name: k }, v));
            }
        });
        return rows;
    }

    function buildMarkdownFromReport(devKey, data) {
        const hw = data.hw || data.hardware || {};
        const ap = data.autopilot || {};
        const tests = normalizeHwTests(data);
        const lines = [];
        lines.push('# Servisni Karton: ' + (data.computer_name || devKey));
        lines.push('');
        lines.push('- **Uređaj:** ' + (((hw.manufacturer || '') + ' ' + (hw.model || '')).trim() || 'N/A'));
        lines.push('- **Serijski broj:** ' + (data.serial_number || hw.serial || hw.serial_number || 'N/A'));
        lines.push('- **Status:** ' + (data.handover_status || data.status || data.status_label || 'N/A'));
        lines.push('- **Datum:** ' + (data.timestamp || 'N/A'));
        lines.push('- **Trajanje:** ' + (data.duration_formatted || (data.duration_seconds ? getWIS().formatDuration(data.duration_seconds) : 'N/A')));
        lines.push('- **Autopilot:** ' + (ap.binary_verdict || ap.status || 'N/A') + (ap.tenant_domain ? ' (' + ap.tenant_domain + ')' : ''));
        if (tests.length > 0) {
            lines.push('');
            lines.push('## HWTest Rezultati');
            tests.forEach(function (t) {
                const name = t.name || t.id || t.test || 'Test';
                const st = String(t.status || t.result || 'UNKNOWN').toUpperCase();
                const det = t.detail || t.message || t.value || '';
                lines.push('- **' + name + ':** ' + st + (det ? ' — ' + det : ''));
            });
        }
        const apps = data.apps || {};
        const appKeys = Object.keys(apps);
        if (appKeys.length > 0) {
            lines.push('');
            lines.push('## Aplikacije');
            appKeys.forEach(function (k) {
                lines.push('- **' + k + ':** ' + apps[k]);
            });
        }
        return lines.join('\n');
    }

    function downloadJson(filename, obj) {
        const blob = new Blob([JSON.stringify(obj, null, 2)], { type: 'application/json;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        window.setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    }

    function renderCertificateHtml(devKey, data) {
        const WIS = getWIS();
        const hw = data.hw || data.hardware || {};
        const ap = data.autopilot || {};
        const smart = data.smart || {};
        const warr = data.warranty || (data.oem && data.oem.warranty) || {};
        const tests = normalizeHwTests(data);
        const apps = data.apps || {};
        const bm = data.benchmark || {};
        const phaseDur = bm.phase_durations_sec || data.phase_durations_sec || {};
        const compName = data.computer_name || devKey || 'N/A';
        const serial = data.serial_number || hw.serial || hw.serial_number || 'N/A';
        const model = ((hw.manufacturer || data.manufacturer || '') + ' ' + (hw.model || data.model || '')).trim() || 'N/A';
        const verdict = String(data.handover_status || data.status || 'N/A').toUpperCase();
        const apVerdict = String(ap.binary_verdict || ap.status || 'NIJE PROVERENO').toUpperCase();

        const testsHtml = tests.length > 0
            ? '<table class="cert-table"><thead><tr><th>Test</th><th>Status</th><th>Detalj</th></tr></thead><tbody>' +
                tests.map(function (t) {
                    return '<tr><td data-label="Test">' + WIS.escapeHtml(t.title || t.name || t.id || '-') + '</td>' +
                        '<td data-label="Status"><strong>' + WIS.escapeHtml(String(t.status || t.result || 'N/A').toUpperCase()) + '</strong></td>' +
                        '<td data-label="Detalj">' + WIS.escapeHtml(t.metric_summary || t.reason || t.detail || t.message || t.value || '-') + '</td></tr>';
                }).join('') +
              '</tbody></table>'
            : '<p style="font-size:9pt; color:#475569;">Nema evidentiranih HWTest rezultata.</p>';

        const appsKeys = Object.keys(apps);
        const appsHtml = appsKeys.length > 0
            ? '<div class="cert-grid">' + appsKeys.map(function (k) {
                return '<div><strong>' + WIS.escapeHtml(k) + ':</strong> ' + WIS.escapeHtml(String(apps[k])) + '</div>';
            }).join('') + '</div>'
            : '<p style="font-size:9pt; color:#475569;">Nema evidentiranih aplikacija.</p>';

        const pdKeys = Object.keys(phaseDur);
        const pdHtml = pdKeys.length > 0
            ? '<div class="cert-grid">' + pdKeys.map(function (k) {
                return '<div><strong>' + WIS.escapeHtml(k) + ':</strong> ' + WIS.escapeHtml(WIS.formatDuration(phaseDur[k])) + '</div>';
            }).join('') + '</div>'
            : '<p style="font-size:9pt; color:#475569;">Ukupno trajanje: ' + WIS.escapeHtml(data.duration_formatted || WIS.formatDuration(data.duration_seconds || 0)) + '</p>';

        const qrUrl = (WIS.getDeviceQrUrl && typeof WIS.getDeviceQrUrl === 'function')
            ? WIS.getDeviceQrUrl(data || { device_id: devKey, serial_number: serial }, 'karton')
            : '';
        const qrBlock = (qrUrl && WIS.renderQrSvg)
            ? '<div style="background:#fff; padding:4px; border:1px solid #cbd5e1; border-radius:4px; line-height:0; flex-shrink:0;">' + WIS.renderQrSvg(qrUrl, 84) + '</div>'
            : '';

        return '<div class="cert-page">' +
            '<div class="cert-header" style="align-items:center; gap:14px;">' +
                '<div style="flex:1;">' +
                    '<div class="cert-brand">IG-Systems | WIS Service Sertifikat</div>' +
                    '<div class="cert-subtitle">Servisni karton i potvrda kvaliteta pripreme radne stanice</div>' +
                '</div>' +
                '<div class="cert-meta">' +
                    '<div>Uređaj: ' + WIS.escapeHtml(compName) + '</div>' +
                    '<div>S/N: ' + WIS.escapeHtml(serial) + '</div>' +
                    '<div>Datum: ' + WIS.escapeHtml(WIS.formatDateTime(data.timestamp || Date.now())) + '</div>' +
                '</div>' +
                qrBlock +
            '</div>' +
            '<div class="cert-verdict">' +
                '<span>STATUS PREDAJE: ' + WIS.escapeHtml(verdict) + '</span>' +
                '<span>AUTOPILOT: ' + WIS.escapeHtml(apVerdict) + '</span>' +
            '</div>' +
            '<div class="cert-section">' +
                '<h3>Identitet i Hardver</h3>' +
                '<div class="cert-grid">' +
                    '<div><strong>Model:</strong> ' + WIS.escapeHtml(model) + '</div>' +
                    '<div><strong>Serijski broj:</strong> ' + WIS.escapeHtml(serial) + '</div>' +
                    '<div><strong>CPU:</strong> ' + WIS.escapeHtml(hw.cpu || 'N/A') + '</div>' +
                    '<div><strong>RAM:</strong> ' + WIS.escapeHtml(hw.ram || 'N/A') + '</div>' +
                    '<div><strong>SMART zdravlje:</strong> ' + WIS.escapeHtml((smart.ssd_health !== undefined && smart.ssd_health !== null) ? (smart.ssd_health + '%') : (smart.SsdHealth !== undefined && smart.SsdHealth !== null ? (smart.SsdHealth + '%') : 'N/A')) + '</div>' +
                    '<div><strong>Garancija:</strong> ' + WIS.escapeHtml(warr.status_label || (warr.in_warranty ? 'U garanciji' : (warr.in_warranty === false ? 'Van garancije' : 'N/A'))) + '</div>' +
                    '<div><strong>WIM profil:</strong> ' + WIS.escapeHtml((data.image_type || 'N/A') + (data.wim_version ? ' (' + data.wim_version + ')' : '')) + '</div>' +
                    '<div><strong>Autopilot tenant:</strong> ' + WIS.escapeHtml(ap.tenant_domain || ap.tenant || '-') + '</div>' +
                '</div>' +
            '</div>' +
            '<div class="cert-section">' +
                '<h3>HWTest Matrica</h3>' +
                testsHtml +
            '</div>' +
            '<div class="cert-section">' +
                '<h3>Instalirane Aplikacije</h3>' +
                appsHtml +
            '</div>' +
            '<div class="cert-section">' +
                '<h3>Trajanje po Fazama</h3>' +
                pdHtml +
            '</div>' +
            (data.notes || data.summary ? '<div class="cert-section"><h3>Napomene</h3><p style="font-size:9.5pt; margin:0;">' + WIS.escapeHtml(data.notes || data.summary) + '</p></div>' : '') +
            '<div class="cert-footer">' +
                '<span>Generisano automatski putem WIS ServisHub sistema</span>' +
                '<span>Provera potpisana: ________________________</span>' +
            '</div>' +
        '</div>';
    }

    function buildQrPanelHtml(devKey, devObj, copyBtnId, opts) {
        const WIS = getWIS();
        if (!WIS.getDeviceQrUrl || !WIS.renderQrSvg) return '';
        const qrUrl = WIS.getDeviceQrUrl(devObj || devKey, 'karton');
        const isPublic = Boolean(WIS.state && WIS.state.publicUrl);
        const collapsible = Boolean(opts && opts.collapsible);
        const innerBody =
            '<div class="panel-body">' +
                '<div class="qr-card">' +
                    '<div class="qr-svg-wrap">' + WIS.renderQrSvg(qrUrl, 132) + '</div>' +
                    '<div class="qr-meta">' +
                        '<div class="kv-label">Link do servisnog kartona</div>' +
                        '<div class="qr-url-code mono">' + WIS.escapeHtml(qrUrl) + '</div>' +
                        '<div class="text-muted" style="font-size:0.78rem; line-height:1.4;">' +
                            (isPublic
                                ? 'Skeniraj telefonom bilo gde. Pristup je zaštićen serviserskom prijavom (sesija traje 30 dana).'
                                : 'Skeniraj telefonom u lokalnoj mreži servisa.') +
                        '</div>' +
                        '<div style="display:flex; gap:8px; flex-wrap:wrap; margin-top:4px;">' +
                            '<button type="button" class="btn btn-secondary btn-sm" id="' + WIS.escapeHtml(copyBtnId) + '">' + WIS.icon('copy', 13) + '<span>Kopiraj link</span></button>' +
                        '</div>' +
                    '</div>' +
                '</div>' +
            '</div>';
        if (collapsible) {
            return '<details class="panel qr-panel qr-collapsible">' +
                '<summary class="panel-header">' +
                    '<span class="panel-title">' + WIS.icon('qrcode', 15) + '<span>QR pristup sa mobilnog</span></span>' +
                    '<div style="display:flex; align-items:center; gap:6px;">' +
                        '<span class="badge ' + (isPublic ? 'badge-success' : 'badge-neutral') + '">' + (isPublic ? 'HTTPS Javni' : 'LAN') + '</span>' +
                        '<span class="qr-toggle-hint">Prikaži QR</span>' +
                    '</div>' +
                '</summary>' +
                innerBody +
            '</details>';
        }
        return '<div class="panel qr-panel" style="margin-top:14px;">' +
            '<div class="panel-header"><span class="panel-title">' + WIS.icon('qrcode', 15) + '<span>QR pristup sa mobilnog</span></span>' +
            '<span class="badge ' + (isPublic ? 'badge-success' : 'badge-neutral') + '">' + (isPublic ? 'HTTPS Javni' : 'LAN') + '</span></div>' +
            innerBody +
        '</div>';
    }

    async function printCertificate(devKey, reportData) {
        const WIS = getWIS();
        const root = document.getElementById('print-certificate-root');
        if (!root) return;
        let data = reportData;
        if (!data) {
            try {
                const res = await WIS.api('/api/devices/' + encodeURIComponent(devKey) + '/report');
                if (!res.ok) throw new Error('Servisni karton nije pronađen (HTTP ' + res.status + ').');
                data = await res.json();
            } catch (err) {
                WIS.showToast(err.message || 'Nije moguće učitati karton za štampu.', 'error');
                return;
            }
        }
        root.innerHTML = renderCertificateHtml(devKey, data);
        window.print();
    }

    async function renderReport() {
        const WIS = getWIS();
        const body = document.getElementById('cockpit-drawer-body');
        if (!body) return;
        const devKey = currentDevKey;
        body.innerHTML = '<div class="skeleton" style="height:180px;"></div>';

        try {
            const res = await WIS.api('/api/devices/' + encodeURIComponent(devKey) + '/report');
            if (!isOpen() || currentTab !== 'report' || currentDevKey !== devKey) return;
            if (!res.ok) {
                throw new Error('Servisni karton još nije dostupan za ovaj uređaj (HTTP ' + res.status + ').');
            }
            const data = await res.json();
            currentReportData = data;
            const hw = data.hw || data.hardware || {};
            const ap = data.autopilot || {};
            const warr = data.warranty || (data.oem && data.oem.warranty) || null;
            const tests = normalizeHwTests(data);
            const apps = data.apps || {};
            const bm = data.benchmark || {};
            const phaseDur = bm.phase_durations_sec || data.phase_durations_sec || {};

            const hwtestHtml = tests.length === 0
                ? '<div class="text-muted" style="font-size:0.84rem;">Nema zabeleženih HWTest rezultata.</div>'
                : '<div class="table-wrap"><table class="data-table"><thead><tr><th>Test</th><th>Status</th><th>Detalj</th></tr></thead><tbody>' +
                    tests.map(function (t) {
                        const st = String(t.status || t.result || 'SKIP').toUpperCase();
                        const bCls = (st === 'PASS' || st === 'PASSED' || st === 'OK') ? 'badge-success'
                            : (st === 'FAIL' || st === 'FAILED' || st === 'ERROR' ? 'badge-danger' : 'badge-warning');
                        return '<tr>' +
                            '<td data-label="Test">' + WIS.escapeHtml(t.title || t.name || t.id || '-') + '</td>' +
                            '<td data-label="Status"><span class="badge ' + bCls + '">' + WIS.escapeHtml(st) + '</span></td>' +
                            '<td data-label="Detalj" class="text-muted" style="font-size:0.8rem;">' + WIS.escapeHtml(t.metric_summary || t.reason || t.detail || t.message || t.value || '-') + '</td>' +
                        '</tr>';
                    }).join('') +
                  '</tbody></table></div>';

            const appKeys = Object.keys(apps);
            const appsHtml = appKeys.length > 0
                ? appKeys.map(function (k) {
                    const st = String(apps[k]);
                    const cls = (st === 'Completed' || st === 'OK') ? 'badge-success' : (st === 'Failed' ? 'badge-danger' : 'badge-neutral');
                    return '<span class="badge ' + cls + '">' + WIS.escapeHtml(k) + ': ' + WIS.escapeHtml(st) + '</span>';
                }).join(' ')
                : '<span class="text-muted">N/A</span>';

            const pdKeys = Object.keys(phaseDur);
            const pdHtml = pdKeys.length > 0
                ? '<div class="kv-grid">' + pdKeys.map(function (k) {
                    return '<div class="kv-item"><div class="kv-label">' + WIS.escapeHtml(k) + '</div><div class="kv-val mono tabular-nums">' + WIS.escapeHtml(WIS.formatDuration(phaseDur[k])) + '</div></div>';
                }).join('') + '</div>'
                : '<div class="text-muted" style="font-size:0.84rem;">Ukupno trajanje: <strong class="mono">' + WIS.escapeHtml(data.duration_formatted || WIS.formatDuration(data.duration_seconds || 0)) + '</strong></div>';

            const licenseInfo = data.license || data.windows_license || (data.oem && data.oem.license) || null;
            const licenseText = typeof licenseInfo === 'string' ? licenseInfo
                : (licenseInfo && typeof licenseInfo === 'object' ? (licenseInfo.status || licenseInfo.type || 'N/A') : 'N/A');

            body.innerHTML =
                '<div class="section-toolbar" style="margin-bottom:14px;">' +
                    '<div class="toolbar-group">' + WIS.getHandoverBadge(data) + WIS.getAutopilotBadge(data) + '</div>' +
                    '<div class="toolbar-group">' +
                        '<button type="button" class="btn btn-primary btn-sm" id="ck-rep-print-btn">' + WIS.icon('print', 14) + '<span>Štampaj / PDF</span></button>' +
                        '<button type="button" class="btn btn-secondary btn-sm" id="ck-rep-json-btn">' + WIS.icon('download', 14) + '<span>Preuzmi JSON</span></button>' +
                        '<button type="button" class="btn btn-secondary btn-sm" id="ck-rep-md-btn">' + WIS.icon('copy', 14) + '<span>Kopiraj Markdown</span></button>' +
                    '</div>' +
                '</div>' +

                '<div class="panel" style="margin-bottom:14px;">' +
                    '<div class="panel-header"><span class="panel-title">' + WIS.icon('records', 15) + '<span>Identitet & Hardver</span></span></div>' +
                    '<div class="panel-body"><div class="kv-grid">' +
                        '<div class="kv-item"><div class="kv-label">Računar</div><div class="kv-val mono">' + WIS.escapeHtml(data.computer_name || devKey) + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">Serijski broj</div><div class="kv-val mono">' + WIS.escapeHtml(data.serial_number || hw.serial || hw.serial_number || 'N/A') + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">Proizvođač & Model</div><div class="kv-val">' + WIS.escapeHtml(((hw.manufacturer || data.manufacturer || '') + ' ' + (hw.model || data.model || '')).trim() || 'N/A') + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">CPU</div><div class="kv-val">' + WIS.escapeHtml(hw.cpu || 'N/A') + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">RAM</div><div class="kv-val">' + WIS.escapeHtml(hw.ram || 'N/A') + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">Datum servisa</div><div class="kv-val mono">' + WIS.escapeHtml(WIS.formatDateTime(data.timestamp)) + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">WIM profil</div><div class="kv-val mono">' + WIS.escapeHtml((data.image_type || 'N/A') + (data.wim_version ? ' (' + data.wim_version + ')' : '')) + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">Trajanje</div><div class="kv-val mono tabular-nums">' + WIS.escapeHtml(data.duration_formatted || WIS.formatDuration(data.duration_seconds || 0)) + '</div></div>' +
                    '</div></div>' +
                '</div>' +

                '<div class="panel" style="margin-bottom:14px;">' +
                    '<div class="panel-header"><span class="panel-title">' + WIS.icon('checkCircle', 15) + '<span>HWTest Matrica</span></span></div>' +
                    '<div class="panel-body">' + hwtestHtml + '</div>' +
                '</div>' +

                '<div class="panel" style="margin-bottom:14px;">' +
                    '<div class="panel-header"><span class="panel-title">' + WIS.icon('shield', 15) + '<span>Autopilot, Licenca & Garancija</span></span></div>' +
                    '<div class="panel-body"><div class="kv-grid">' +
                        '<div class="kv-item"><div class="kv-label">Autopilot</div><div class="kv-val">' + WIS.getAutopilotBadge(data) + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">Tenant / Uređaj</div><div class="kv-val mono">' + WIS.escapeHtml(ap.tenant_domain || ap.tenant || ap.assigned_device_name || 'N/A') + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">Licenca</div><div class="kv-val">' + WIS.escapeHtml(licenseText) + '</div></div>' +
                        '<div class="kv-item"><div class="kv-label">Garancija</div><div class="kv-val">' + (warr ? WIS.getWarrantyBadge(warr) : '<span class="text-muted">N/A</span>') + '</div></div>' +
                    '</div></div>' +
                '</div>' +

                '<div class="panel" style="margin-bottom:14px;">' +
                    '<div class="panel-header"><span class="panel-title">' + WIS.icon('layers', 15) + '<span>Aplikacije</span></span></div>' +
                    '<div class="panel-body" style="display:flex; flex-wrap:wrap; gap:6px;">' + appsHtml + '</div>' +
                '</div>' +

                '<div class="panel" style="margin-bottom:14px;">' +
                    '<div class="panel-header"><span class="panel-title">' + WIS.icon('clock', 15) + '<span>Trajanje po Fazama</span></span></div>' +
                    '<div class="panel-body">' + pdHtml + '</div>' +
                '</div>' +

                ((data.notes || data.summary || (Array.isArray(data.errors) && data.errors.length > 0)) ?
                    '<div class="panel">' +
                        '<div class="panel-header"><span class="panel-title">' + WIS.icon('note', 15) + '<span>Napomene i greške</span></span></div>' +
                        '<div class="panel-body">' +
                            ((data.notes || data.summary) ? '<p style="margin:0 0 8px; font-size:0.86rem;">' + WIS.escapeHtml(data.notes || data.summary) + '</p>' : '') +
                            ((Array.isArray(data.errors) && data.errors.length > 0)
                                ? '<div class="callout callout-danger">' + WIS.icon('alert', 15) + '<div>' + data.errors.map(function (e) { return '<div>' + WIS.escapeHtml(e) + '</div>'; }).join('') + '</div></div>'
                                : '') +
                        '</div>' +
                    '</div>' : '') +
                buildQrPanelHtml(devKey, data, 'ck-rep-qr-copy-btn');

            const pBtn = document.getElementById('ck-rep-print-btn');
            if (pBtn) pBtn.addEventListener('click', function () { printCertificate(devKey, data); });
            const jBtn = document.getElementById('ck-rep-json-btn');
            if (jBtn) jBtn.addEventListener('click', function () {
                const sn = data.serial_number || hw.serial || devKey;
                downloadJson('karton_' + String(sn).replace(/[^A-Za-z0-9_.-]/g, '_') + '.json', data);
            });
            const mBtn = document.getElementById('ck-rep-md-btn');
            if (mBtn) mBtn.addEventListener('click', function () {
                WIS.copyText(buildMarkdownFromReport(devKey, data), 'Markdown karton');
            });
            const qrRepCopy = document.getElementById('ck-rep-qr-copy-btn');
            if (qrRepCopy) {
                qrRepCopy.addEventListener('click', function () {
                    WIS.copyText(WIS.getDeviceQrUrl(data || devKey, 'karton'), 'QR link kartona');
                });
            }
        } catch (err) {
            body.innerHTML = '<div class="empty-state">' + WIS.icon('records', 32) + '<h3>Karton nije dostupan</h3><p>' + WIS.escapeHtml(err.message || err) + '</p></div>';
        }
    }

    // =========================================================================
    // TAB 5: ISTORIJA & AGY + FORMA ZA NOVU BELEŠKU
    // =========================================================================
    async function renderHistory() {
        const WIS = getWIS();
        const body = document.getElementById('cockpit-drawer-body');
        if (!body) return;
        const devKey = currentDevKey;
        const d = getActiveDevice();
        const sn = getDeviceSerial(d);

        body.innerHTML = '<div class="skeleton" style="height:180px;"></div>';

        let hist = null;
        try {
            let res = await WIS.api('/api/devices/' + encodeURIComponent(devKey) + '/history');
            if (res.ok) hist = await res.json();
            if ((!hist || (!hist.is_registered && (!hist.interventions || hist.interventions.length === 0))) && sn && sn !== 'UNKNOWN') {
                const resSn = await WIS.api('/api/devices/by-serial/' + encodeURIComponent(sn) + '/history');
                if (resSn.ok) {
                    const bySn = await resSn.json();
                    if (bySn && (bySn.is_registered || (bySn.interventions && bySn.interventions.length > 0))) {
                        hist = bySn;
                    }
                }
            }
        } catch (e) {}

        if (!isOpen() || currentTab !== 'history' || currentDevKey !== devKey) return;
        const data = hist || { device_tag: devKey, serial_number: sn, interventions: [], dnevnik_markdown: '' };
        const interventions = Array.isArray(data.interventions) ? data.interventions : [];

        const listHtml = interventions.length === 0
            ? '<div class="text-muted" style="font-size:0.84rem;">Nema evidentiranih intervencija za ovaj uređaj.</div>'
            : interventions.slice().reverse().map(function (item) {
                const st = String(item.status || 'COMPLETED').toUpperCase();
                const isCrit = st === 'CRITICAL_ISSUE' || st === 'ERROR' || st === 'FAILED' || st.includes('KVAR');
                const cls = isCrit ? 'badge-danger' : (st === 'NOTE' ? 'badge-accent' : 'badge-success');
                return '<div style="padding:10px 12px; border:1px solid var(--border-subtle); border-left:3px solid var(--' + (isCrit ? 'danger' : (st === 'NOTE' ? 'accent' : 'success')) + '); border-radius:var(--radius-sm); margin-bottom:8px;">' +
                    '<div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:4px;">' +
                        '<strong class="mono" style="font-size:0.8rem;">' + WIS.escapeHtml(item.date || item.timestamp || 'N/A') + '</strong>' +
                        '<span class="badge ' + cls + '">' + WIS.escapeHtml(st) + '</span>' +
                    '</div>' +
                    '<div style="font-size:0.86rem; color:var(--text-primary);">' + WIS.escapeHtml(item.summary || 'Nema sažetka') + '</div>' +
                    (item.serviser_id ? '<div class="text-muted" style="font-size:0.75rem; margin-top:4px;">Tehničar: <strong>' + WIS.escapeHtml(item.serviser_id) + '</strong></div>' : '') +
                '</div>';
            }).join('');

        const canAddNote = !(WIS.state && WIS.state.currentUser && typeof WIS.hasPermission === 'function' && !WIS.hasPermission('commands'));
        const agyPanelHtml = canAddNote
            ? '<div class="panel" style="margin-bottom:14px;">' +
                '<div class="panel-header"><span class="panel-title">' + WIS.icon('note', 15) + '<span>Dodaj servisnu belešku / AGY intervenciju</span></span></div>' +
                '<div class="panel-body">' +
                    '<form id="ck-agy-form" style="display:flex; flex-direction:column; gap:10px;">' +
                        '<div class="grid-2">' +
                            '<div class="form-group">' +
                                '<label class="form-label" for="ck-agy-status">Status</label>' +
                                '<select id="ck-agy-status" class="select">' +
                                    '<option value="COMPLETED">Servisiran (AGY)</option>' +
                                    '<option value="CRITICAL_ISSUE">Kvar (AGY)</option>' +
                                    '<option value="NOTE">Napomena</option>' +
                                '</select>' +
                            '</div>' +
                            '<div class="form-group">' +
                                '<label class="form-label" for="ck-agy-tech">Tehničar</label>' +
                                '<input type="text" id="ck-agy-tech" class="input" placeholder="Ime tehničara">' +
                            '</div>' +
                        '</div>' +
                        '<div class="form-group">' +
                            '<label class="form-label" for="ck-agy-title">Naslov / problem *</label>' +
                            '<input type="text" id="ck-agy-title" class="input" required placeholder="Kratak opis nalaza ili problema">' +
                        '</div>' +
                        '<div class="form-group">' +
                            '<label class="form-label" for="ck-agy-work">Izvršeni radovi</label>' +
                            '<textarea id="ck-agy-work" class="textarea" rows="3" placeholder="Opis zamenjenih delova, čišćenja, drajvera ili preporuka..."></textarea>' +
                        '</div>' +
                        '<div style="display:flex; justify-content:flex-end;">' +
                            '<button type="submit" id="ck-agy-submit" class="btn btn-primary btn-sm">' +
                                WIS.icon('check', 14) +
                                '<span>Sačuvaj belešku</span>' +
                            '</button>' +
                        '</div>' +
                    '</form>' +
                '</div>' +
            '</div>'
            : '';

        body.innerHTML =
            agyPanelHtml +

            '<div class="panel" style="margin-bottom:14px;">' +
                '<div class="panel-header"><span class="panel-title">' + WIS.icon('history', 15) + '<span>Vremenska linija (' + interventions.length + ')</span></span></div>' +
                '<div class="panel-body">' + listHtml + '</div>' +
            '</div>' +

            '<div class="panel">' +
                '<div class="panel-header"><span class="panel-title">' + WIS.icon('records', 15) + '<span>Servisni Dnevnik (SERVISNI_DNEVNIK.md)</span></span></div>' +
                '<div class="panel-body">' + WIS.renderMarkdown(data.dnevnik_markdown || '') + '</div>' +
            '</div>';

        const form = document.getElementById('ck-agy-form');
        if (form) {
            form.addEventListener('submit', async function (ev) {
                ev.preventDefault();
                const statusVal = document.getElementById('ck-agy-status').value;
                const techVal = document.getElementById('ck-agy-tech').value.trim();
                const titleVal = document.getElementById('ck-agy-title').value.trim();
                const workVal = document.getElementById('ck-agy-work').value.trim();
                if (!titleVal) {
                    WIS.showToast('Unesite naslov ili opis problema.', 'warning');
                    return;
                }
                const submitBtn = document.getElementById('ck-agy-submit');
                if (submitBtn) submitBtn.disabled = true;

                const nowIso = new Date().toISOString();
                const statusLabelMap = {
                    COMPLETED: 'Servisiran (AGY)',
                    CRITICAL_ISSUE: 'Kvar (AGY)',
                    NOTE: 'Napomena'
                };
                const mdLines = [
                    '### [Datum: ' + WIS.formatDateTime(nowIso) + '] - Status: ' + (statusLabelMap[statusVal] || statusVal),
                    '- **Problem / Naslov:** ' + titleVal
                ];
                if (workVal) mdLines.push('- **Izvršeni radovi:** ' + workVal);
                if (techVal) mdLines.push('- **Tehničar:** ' + techVal);

                const payload = {
                    device_tag: devKey,
                    computer_name: (d && d.computer_name) || devKey,
                    serial_number: sn || undefined,
                    status: statusVal,
                    summary: titleVal + (workVal ? ' — ' + workVal : ''),
                    actions_taken: workVal,
                    serviser_id: techVal || undefined,
                    timestamp: nowIso,
                    dnevnik_entry: mdLines.join('\n')
                };

                try {
                    const res = await WIS.adminFetch('/api/devices/' + encodeURIComponent(devKey) + '/agy-session', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload)
                    });
                    const resp = await res.json().catch(function () { return {}; });
                    if (!res.ok) throw new Error(resp.error || ('HTTP ' + res.status));
                    WIS.showToast('Servisna beleška je sačuvana.', 'success');
                    renderHistory();
                } catch (err) {
                    if (err && err.code === 'ADMIN_AUTH_CANCELLED') {
                        WIS.showToast('Čuvanje beleške otkazano (Admin autorizacija).', 'warning');
                    } else {
                        WIS.showToast('Greška pri čuvanju beleške: ' + (err.message || err), 'error');
                    }
                    if (submitBtn) submitBtn.disabled = false;
                }
            });
        }
    }

    // =========================================================================
    // Javni API za kontrolu Drawera
    // =========================================================================
    function isOpen() {
        const drawer = document.getElementById('cockpit-drawer');
        return Boolean(drawer && drawer.classList.contains('open'));
    }

    function switchTab(tabName) {
        const valid = ['overview', 'monitor', 'logs', 'commands', 'report', 'history'];
        const next = valid.indexOf(tabName) >= 0 ? tabName : 'overview';
        cleanupActiveTabResources();
        currentTab = next;
        overviewDetailView = null;
        getWIS().state.cockpitTab = next;
        syncTabButtons();

        if (next === 'overview') renderOverview();
        else if (next === 'monitor') renderMonitor();
        else if (next === 'logs') renderLogs();
        else if (next === 'commands') renderCommands();
        else if (next === 'report') renderReport();
        else if (next === 'history') renderHistory();
    }

    function open(devKey, initialTab, options) {
        if (!devKey) return;
        const WIS = getWIS();
        const opts = options || {};
        cleanupActiveTabResources();
        currentDevKey = devKey;
        overviewDetailView = null;
        currentRecord = opts.record || null;
        currentReportData = null;
        WIS.state.selectedDeviceId = devKey;
        WIS.state.cockpitOpen = true;

        const backdrop = document.getElementById('cockpit-backdrop');
        const drawer = document.getElementById('cockpit-drawer');
        if (backdrop) {
            backdrop.classList.add('open');
            backdrop.setAttribute('aria-hidden', 'false');
        }
        if (drawer) {
            drawer.classList.add('open');
            drawer.setAttribute('aria-hidden', 'false');
        }

        updateHeader();
        updateStatusFooter();
        switchTab(initialTab || 'overview');

        if (document.documentElement.hasAttribute('data-deeplink-open')) {
            const clearAttr = function () {
                document.documentElement.removeAttribute('data-deeplink-open');
            };
            if (typeof window.requestAnimationFrame === 'function') {
                window.requestAnimationFrame(clearAttr);
            } else {
                window.setTimeout(clearAttr, 30);
            }
        }
    }

    function syncResolvedKey(newKey) {
        if (!isOpen() || !newKey || newKey === currentDevKey) return;
        if (currentDevKey && reportCacheByDev[currentDevKey] && !reportCacheByDev[newKey]) {
            reportCacheByDev[newKey] = reportCacheByDev[currentDevKey];
        }
        currentDevKey = newKey;
        getWIS().state.selectedDeviceId = newKey;
        refreshLive();
    }

    function close() {
        cleanupActiveTabResources();
        document.documentElement.removeAttribute('data-deeplink-open');
        const WIS = getWIS();
        WIS.state.cockpitOpen = false;
        currentDevKey = null;
        overviewDetailView = null;
        currentRecord = null;
        currentReportData = null;

        const footer = document.getElementById('cockpit-drawer-footer');
        if (footer) footer.innerHTML = '';

        const backdrop = document.getElementById('cockpit-backdrop');
        const drawer = document.getElementById('cockpit-drawer');
        if (backdrop) {
            backdrop.classList.remove('open');
            backdrop.setAttribute('aria-hidden', 'true');
        }
        if (drawer) {
            drawer.classList.remove('open');
            drawer.setAttribute('aria-hidden', 'true');
        }
    }

    function handleEscape() {
        if (isOpen()) {
            close();
            return true;
        }
        return false;
    }

    function refreshLive() {
        if (!isOpen()) return;
        updateHeader();
        updateStatusFooter();
        if (currentTab === 'overview') updateOverviewInPlace();
        else if (currentTab === 'monitor') updateMonitorInPlace();
    }

    function init() {
        if (initialized) return;
        initialized = true;

        const closeBtn = document.getElementById('cockpit-close-btn');
        if (closeBtn) closeBtn.addEventListener('click', close);

        const backdrop = document.getElementById('cockpit-backdrop');
        if (backdrop) backdrop.addEventListener('click', close);

        const tabsEl = document.getElementById('cockpit-tabs');
        if (tabsEl) {
            tabsEl.addEventListener('click', function (ev) {
                const btn = ev.target.closest('[data-cockpit-tab]');
                if (!btn) return;
                switchTab(btn.getAttribute('data-cockpit-tab'));
            });
        }
    }

    window.CockpitUI = {
        init: init,
        open: open,
        close: close,
        switchTab: switchTab,
        isOpen: isOpen,
        handleEscape: handleEscape,
        refreshLive: refreshLive,
        syncResolvedKey: syncResolvedKey,
        printCertificate: printCertificate,
        extractLabelSpecsAndPeripherals: extractLabelSpecsAndPeripherals,
        formatAutopilotCompact: formatAutopilotCompact,
        summarizeHwTests: summarizeHwTests,
        summarizeApps: summarizeApps
    };
})(window, document);
