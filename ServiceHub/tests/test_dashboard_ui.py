"""
tests.test_dashboard_ui
=======================
Testovi za verifikaciju redizajniranog 6-sekcijskog ServiceHub Web Dashboard-a
(HTML5/CSS3/Vanilla JS, Precision Dark + Light tema, zero-dependency, WIS-TASK-282).

Proverava:
- DOCTYPE, naslov, `ServisHub v{VERSION}`, 0 emoji, 0 eksternih CDN/http(s) resursa,
  0 `window.prompt`/`window.alert`/`window.confirm` poziva.
- Čist build bez zaostalih placeholder-a i bez starog `dashboard.css`/`dashboard.js`.
- Sintaksnu ispravnost spojenog JS-a preko `node --check` (ako je `node` dostupan).
- Svih 6 sekcija, desktop + mobile navigaciju, `switchSection` i `switchTab`.
- Precision Dark + Light temu, čiste inline SVG ikonice (`WIS_ICONS`), `@media print` i
  `#print-certificate-root`.
- Flotu (KPI, filteri, Table/Grid toggle, Bulk bar + `device_ids`, `td[data-label]`).
- Klizni Cockpit Drawer (5 tabova, 1 Hz screen mirror, fullscreen modal, Live SSE terminal,
  svih 11 daljinskih komandi + ACK istorija, Servisni Karton + Print/PDF, Istorija + AGY forma).
- Arhivu Kartona, Drajvere & Model DNA (svih 5 OEM vendora), Windows Zakrpe, WIS Medijum
  (`ZASTICENO`), Analitiku & Sistem (`server_vitals`, inline SVG), Admin Token i Confirm modale.
- Očuvani `// WIS_STATUS_CONTRACT_START` i `// WIS_STATUS_CONTRACT_END`.
"""

import re
import shutil
import subprocess
import tempfile
import unittest
import os

from servishub.web.dashboard import HTML_DASHBOARD, build_dashboard_html
from servishub.version import VERSION


EXPECTED_REMOTE_COMMANDS = (
    "unlock_driver_gate",
    "retry_phase",
    "jump_to_phase",
    "re_resolve_drivers",
    "reboot_and_resume",
    "apply_payload_update",
    "skip_step",
    "cancel",
    "abort",
    "reboot_pxe",
    "reboot_uefi",
)

EXPECTED_OEM_VENDORS = ("HP", "Dell", "Lenovo", "Fujitsu", "Microsoft")

EXPECTED_SECTIONS = ("fleet", "records", "drivers", "updates", "wis", "analytics")

EXPECTED_COCKPIT_TABS = ("overview", "monitor", "logs", "commands", "report", "history")

EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


class TestDashboardUI(unittest.TestCase):
    """Testovi za spojeni 6-sekcijski HTML_DASHBOARD."""

    def test_01_doctype_title_zero_dependency_and_no_legacy_refs(self):
        self.assertIn("<!DOCTYPE html>", HTML_DASHBOARD)
        self.assertIn("<title>WIS Service | ServisHub Centralni Sistem</title>", HTML_DASHBOARD)
        self.assertIn("ServisHub v" + VERSION, HTML_DASHBOARD)

        # Nema nepopunjenih build placeholder-a
        for placeholder in (
            "<!-- __DASHBOARD_CSS__ -->",
            "<!-- __DASHBOARD_JS__ -->",
            "__WIS_VERSION__",
        ):
            self.assertNotIn(placeholder, HTML_DASHBOARD)

        # Stari dashboard.css / dashboard.js nisu uključeni u spojeni HTML
        self.assertNotIn("dashboard.css", HTML_DASHBOARD)
        self.assertNotIn("dashboard.js", HTML_DASHBOARD)

        # 0 emoji karaktera
        emojis = EMOJI_RE.findall(HTML_DASHBOARD)
        self.assertEqual(emojis, [], f"Pronađeni emoji karakteri u HTML_DASHBOARD: {set(emojis)}")

        # 0 eksternih CDN / http(s) script ili link referenci
        external_refs = re.findall(
            r"<(?:script|link)[^>]*(?:src|href)=[\"']https?://[^\"']+[\"']",
            HTML_DASHBOARD,
            re.IGNORECASE,
        )
        self.assertEqual(external_refs, [], f"Pronađene eksterne reference: {external_refs}")

        # 0 nativnih browser dijaloga
        self.assertNotIn("window.prompt(", HTML_DASHBOARD)
        self.assertNotIn("window.alert(", HTML_DASHBOARD)
        self.assertNotIn("window.confirm(", HTML_DASHBOARD)

        # Dinamički build vraća isti sadržaj
        self.assertEqual(build_dashboard_html(), HTML_DASHBOARD)

    def test_02_six_sections_and_navigation(self):
        for sec in EXPECTED_SECTIONS:
            self.assertIn(f'id="sec-{sec}"', HTML_DASHBOARD)
            self.assertIn(f'id="nav-{sec}"', HTML_DASHBOARD)
            self.assertIn(f'id="mnav-{sec}"', HTML_DASHBOARD)
            self.assertIn(f'data-nav-section="{sec}"', HTML_DASHBOARD)

        self.assertIn("function switchSection(", HTML_DASHBOARD)
        self.assertIn("window.switchSection", HTML_DASHBOARD)
        self.assertIn("window.switchTab", HTML_DASHBOARD)

    def test_03_theme_svg_icons_and_print_styles(self):
        # Precision Dark + Light tema
        self.assertIn('[data-theme="dark"]', HTML_DASHBOARD)
        self.assertIn('[data-theme="light"]', HTML_DASHBOARD)
        self.assertIn('data-theme="dark"', HTML_DASHBOARD)
        self.assertIn('id="btn-theme-toggle"', HTML_DASHBOARD)
        self.assertIn("servisHubTheme", HTML_DASHBOARD)

        # Čiste inline SVG ikonice
        self.assertIn("window.WIS_ICONS =", HTML_DASHBOARD)
        self.assertIn("hydrateIcons", HTML_DASHBOARD)

        # Print/PDF sertifikat
        self.assertIn("@media print", HTML_DASHBOARD)
        self.assertIn('id="print-certificate-root"', HTML_DASHBOARD)
        self.assertIn(".cert-page", HTML_DASHBOARD)

    def test_04_fleet_kpis_filters_views_and_bulk_bar(self):
        self.assertIn('id="fleet-kpis"', HTML_DASHBOARD)
        self.assertIn('id="fleet-search-input"', HTML_DASHBOARD)
        self.assertIn('id="fleet-filters"', HTML_DASHBOARD)
        self.assertIn('id="fleet-select-all"', HTML_DASHBOARD)
        self.assertIn('id="fleet-view-toggle"', HTML_DASHBOARD)
        self.assertIn('data-view="table"', HTML_DASHBOARD)
        self.assertIn('data-view="grid"', HTML_DASHBOARD)
        self.assertIn('id="fleet-bulk-bar"', HTML_DASHBOARD)
        self.assertIn('id="fleet-container"', HTML_DASHBOARD)

        # Bulk komanda na API sa device_ids + pravi endpoint za učitavanje flote (/api/devices, nikad goli /api/fleet)
        self.assertIn("/api/devices", HTML_DASHBOARD)
        self.assertIn("/api/fleet/command", HTML_DASHBOARD)
        self.assertIn("device_ids", HTML_DASHBOARD)
        bare_fleet_refs = re.findall(r"/api/fleet(?!/command)\b", HTML_DASHBOARD)
        self.assertEqual(
            bare_fleet_refs,
            [],
            f"Pronađene nepostojeće /api/fleet reference u HTML_DASHBOARD: {bare_fleet_refs}",
        )

        # Responsivna tabela preko td[data-label]
        self.assertIn("td[data-label]", HTML_DASHBOARD)
        self.assertIn("data-label=", HTML_DASHBOARD)

    def test_05_cockpit_drawer_tabs_mirror_logs_commands_report_history(self):
        # Klizni drawer i 5 tabova
        self.assertIn('id="cockpit-drawer"', HTML_DASHBOARD)
        self.assertIn('id="cockpit-backdrop"', HTML_DASHBOARD)
        self.assertIn('id="cockpit-tabs"', HTML_DASHBOARD)
        self.assertIn('id="cockpit-drawer-body"', HTML_DASHBOARD)
        self.assertIn('id="cockpit-drawer-footer"', HTML_DASHBOARD)
        for tab in EXPECTED_COCKPIT_TABS:
            self.assertIn(f'data-cockpit-tab="{tab}"', HTML_DASHBOARD)

        # 1 Hz Screen Mirror + fullscreen modal
        self.assertIn("/screen-frame.jpg?t=", HTML_DASHBOARD)
        self.assertIn('id="screen-fullscreen-modal"', HTML_DASHBOARD)
        self.assertIn('id="screen-fullscreen-img"', HTML_DASHBOARD)

        # Live SSE terminal
        self.assertIn("/api/stream/", HTML_DASHBOARD)

        # Svih 11 allowlist daljinskih komandi + ACK istorija
        for cmd in EXPECTED_REMOTE_COMMANDS:
            self.assertIn(
                cmd,
                HTML_DASHBOARD,
                f"Nedostaje daljinska komanda '{cmd}' u HTML_DASHBOARD",
            )
        self.assertRegex(HTML_DASHBOARD, r"/api/devices/[^\n]*?/commands")

        # Servisni Karton + Print/PDF
        self.assertRegex(HTML_DASHBOARD, r"/api/devices/[^\n]*?/report")
        self.assertIn("printCertificate", HTML_DASHBOARD)

        # Istorija + AGY forma
        self.assertRegex(HTML_DASHBOARD, r"/api/devices/[^\n]*?/history")
        self.assertRegex(HTML_DASHBOARD, r"/api/devices/[^\n]*?/agy-session")
        self.assertIn("SERVISNI_DNEVNIK.md", HTML_DASHBOARD)
        self.assertIn("renderMarkdown", HTML_DASHBOARD)

    def test_06_records_archive_section(self):
        self.assertIn('id="records-search-input"', HTML_DASHBOARD)
        self.assertIn('id="records-filters"', HTML_DASHBOARD)
        self.assertIn('id="records-refresh-btn"', HTML_DASHBOARD)
        self.assertIn('id="records-container"', HTML_DASHBOARD)
        self.assertIn("/api/reports", HTML_DASHBOARD)

    def test_07_drivers_pool_model_dna_and_predictive(self):
        self.assertIn('id="drivers-subtabs"', HTML_DASHBOARD)
        self.assertIn('data-driver-tab="pool"', HTML_DASHBOARD)
        self.assertIn('data-driver-tab="profiles"', HTML_DASHBOARD)
        self.assertIn('data-driver-tab="predictive"', HTML_DASHBOARD)

        # Svih 5 OEM vendora
        for vendor in EXPECTED_OEM_VENDORS:
            self.assertIn(vendor, HTML_DASHBOARD, f"Nedostaje OEM vendor: {vendor}")

        # Driver pool + Model DNA + Predictive API rute
        for route in (
            "/api/drivers/pool/stats",
            "/api/drivers/pool/manifests",
            "/api/drivers/pool/sync-catalogs",
            "/api/drivers/pool/ingest-oem",
            "/api/drivers/pool/migrate",
            "/api/drivers/pool/prune",
            "/api/model-profiles",
            "/api/model-profile/keyboard",
            "/api/model-profile/usb",
            "/api/predictive/status",
            "/api/predictive/prewarm",
        ):
            self.assertIn(route, HTML_DASHBOARD, f"Nedostaje ruta: {route}")

    def test_08_windows_updates_section(self):
        self.assertIn('id="updates-kpis"', HTML_DASHBOARD)
        self.assertIn('id="updates-controls"', HTML_DASHBOARD)
        self.assertIn('id="updates-search-input"', HTML_DASHBOARD)
        self.assertIn('id="updates-container"', HTML_DASHBOARD)
        for route in (
            "/api/updates/status",
            "/api/updates/cache-kb",
            "/api/updates/upload",
            "/api/updates/prune",
            "/api/updates/download",
        ):
            self.assertIn(route, HTML_DASHBOARD, f"Nedostaje ruta: {route}")

    def test_09_wis_media_and_protected_disk_badge(self):
        self.assertIn('id="wis-iso-card"', HTML_DASHBOARD)
        self.assertIn('id="wis-payload-card"', HTML_DASHBOARD)
        self.assertIn('id="wis-usb-builder-card"', HTML_DASHBOARD)
        for route in (
            "/api/wis/iso/info",
            "/api/wis/iso/download",
            "/api/payload/version",
            "/api/wis/usb/list",
            "/api/wis/usb/burn",
            "/api/wis/usb/progress",
        ):
            self.assertIn(route, HTML_DASHBOARD, f"Nedostaje ruta: {route}")
        self.assertIn("ZASTICENO", HTML_DASHBOARD)

    def test_10_analytics_vitals_and_modals(self):
        self.assertIn('id="analytics-benchmark-section"', HTML_DASHBOARD)
        self.assertIn('id="analytics-vitals-section"', HTML_DASHBOARD)
        self.assertIn("/api/benchmark/summary", HTML_DASHBOARD)
        self.assertIn("<svg", HTML_DASHBOARD)
        self.assertIn("server_vitals", HTML_DASHBOARD)

        # Admin token modal, potvrda komande i toast
        self.assertIn('id="admin-token-modal"', HTML_DASHBOARD)
        self.assertIn('id="admin-token-input"', HTML_DASHBOARD)
        self.assertIn('id="command-confirm-modal"', HTML_DASHBOARD)
        self.assertIn('id="command-confirm-message"', HTML_DASHBOARD)
        self.assertIn('id="btn-confirm-command-action"', HTML_DASHBOARD)
        self.assertIn('id="toast-container"', HTML_DASHBOARD)

        # Low-disk warning baner
        self.assertIn('id="low-disk-warning-banner"', HTML_DASHBOARD)

    def test_11_status_contract_markers_preserved(self):
        self.assertIn("// WIS_STATUS_CONTRACT_START", HTML_DASHBOARD)
        self.assertIn("// WIS_STATUS_CONTRACT_END", HTML_DASHBOARD)
        start_idx = HTML_DASHBOARD.index("// WIS_STATUS_CONTRACT_START")
        end_idx = HTML_DASHBOARD.index("// WIS_STATUS_CONTRACT_END")
        self.assertLess(start_idx, end_idx)

    def test_12_merged_inline_js_passes_node_syntax_check(self):
        if shutil.which("node") is None:
            self.skipTest("node nije instaliran u okruženju")

        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", HTML_DASHBOARD)
        self.assertGreaterEqual(len(scripts), 1, "Očekivan bar jedan inline <script> blok")

        for idx, script_src in enumerate(scripts):
            fd, tmp_path = tempfile.mkstemp(suffix=".js", prefix=f"wis_dash_s{idx}_")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(script_src)
                res = subprocess.run(
                    ["node", "--check", tmp_path],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    res.returncode,
                    0,
                    f"node --check pao za <script>[{idx}]:\n{res.stderr}",
                )
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


    def test_13_qr_and_public_url_integration(self):
        self.assertIn("renderQrSvg", HTML_DASHBOARD)
        self.assertIn("getDeviceQrUrl", HTML_DASHBOARD)
        self.assertIn("public_url", HTML_DASHBOARD)
        self.assertIn("QR pristup sa mobilnog", HTML_DASHBOARD)
        self.assertIn("data-deeplink-open", HTML_DASHBOARD)
        self.assertIn("syncResolvedKey", HTML_DASHBOARD)

    def test_14_label_specs_and_peripherals_in_overview(self):
        self.assertLess(
            HTML_DASHBOARD.index('id="cockpit-drawer-body"'),
            HTML_DASHBOARD.index('id="cockpit-drawer-footer"'),
            "cockpit-drawer-footer mora biti ispod cockpit-drawer-body",
        )
        self.assertIn("function updateStatusFooter(", HTML_DASHBOARD)
        self.assertIn("ck-device-status-card", HTML_DASHBOARD)
        self.assertIn("ck-label-specs-card", HTML_DASHBOARD)
        self.assertIn("function renderMonitor(", HTML_DASHBOARD)
        ov_start = HTML_DASHBOARD.index("function renderOverview(")
        mon_start = HTML_DASHBOARD.index("function renderMonitor(")
        ov_body = HTML_DASHBOARD[ov_start:mon_start]
        mon_body = HTML_DASHBOARD[mon_start:HTML_DASHBOARD.index("function pollMirrorFrame(")]
        self.assertIn("ck-label-specs-card", ov_body, "ck-label-specs-card mora biti u renderOverview")
        self.assertIn("ck-summary-checks-card", HTML_DASHBOARD)
        self.assertIn("ck-btn-open-tests", HTML_DASHBOARD)
        self.assertIn("ck-btn-open-apps", HTML_DASHBOARD)
        self.assertIn("function renderOverviewDetail(", HTML_DASHBOARD)
        self.assertNotIn("gauge-grid", ov_body, "gauge-grid ne sme više biti u renderOverview")
        self.assertIn("gauge-grid", mon_body, "gauge-grid mora biti u renderMonitor")
        self.assertIn("Specifikacije &amp; Periferije", HTML_DASHBOARD)
        self.assertIn("label-spec-grid", HTML_DASHBOARD)
        for p in ("IR kamera", "Otisak prsta", "Svetleća tastatura", "SmartCard", "4G LTE", "Touchscreen", "eSIM", "NFC"):
            self.assertIn(p, HTML_DASHBOARD)


if __name__ == "__main__":
    unittest.main()
