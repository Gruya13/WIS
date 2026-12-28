"""
tests.test_public_access_and_qr
===============================
Testovi za Cloudflare Tunnel public_url, Public Proxy Auth Gate (fail-closed,
HMAC sesija, rate-limit, open-redirect zaštita) i offline QR-to-SVG generator.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

from servishub.config import HubConfig
from servishub.handlers import ServisHubHandler, _PUBLIC_LOGIN_FAILS, _PUBLIC_LOGIN_LOCK
from servishub.telemetry import FleetStore


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestPublicAccessAndQr(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="wis_pub_auth_")
        with _PUBLIC_LOGIN_LOCK:
            _PUBLIC_LOGIN_FAILS.clear()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        with _PUBLIC_LOGIN_LOCK:
            _PUBLIC_LOGIN_FAILS.clear()

    def _start_server(self, public_url="https://wis.ig-systems.rs", admin_token="servis-secret-99"):
        cfg = HubConfig(
            host="127.0.0.1",
            port=0,
            base_dir=self.tmp_dir,
            storage_dir=os.path.join(self.tmp_dir, "storage"),
            logs_dir=os.path.join(self.tmp_dir, "logs"),
            admin_token=admin_token,
            public_url=public_url,
            allow_unauthenticated_lan=False,
        )
        store = FleetStore(reports_dir=cfg.reports_dir, live_logs_dir=cfg.live_logs_dir)
        store.record_heartbeat({"computer_name": "TK-PF4C87T7", "phase": 3, "worker_progress": 50}, "192.168.170.55")

        class _TestHandler(ServisHubHandler):
            def log_message(self, format, *args):
                pass

        _TestHandler.config = cfg
        _TestHandler.fleet_store = store
        _TestHandler.start_time = 100.0
        _TestHandler.driver_cache_mgr = None
        _TestHandler.driver_pool_mgr = None
        _TestHandler.ms_catalog_scraper = None
        _TestHandler.predictive_mgr = None

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _TestHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return f"http://127.0.0.1:{port}", cfg

    def _request(self, url, method="GET", headers=None, data=None):
        opener = urllib.request.build_opener(_NoRedirectHandler())
        req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read().decode("utf-8", errors="replace")

    def test_01_config_public_url_and_cors(self):
        cfg = HubConfig(
            base_dir=self.tmp_dir,
            storage_dir=os.path.join(self.tmp_dir, "s"),
            logs_dir=os.path.join(self.tmp_dir, "l"),
            public_url="https://wis.ig-systems.rs/",
            cors_origins=[],
        )
        self.assertEqual(cfg.public_url, "https://wis.ig-systems.rs")
        self.assertEqual(cfg.public_host, "wis.ig-systems.rs")
        self.assertIn("https://wis.ig-systems.rs", cfg.cors_origins)

        cfg_bad = HubConfig(
            base_dir=self.tmp_dir,
            storage_dir=os.path.join(self.tmp_dir, "s2"),
            logs_dir=os.path.join(self.tmp_dir, "l2"),
            public_url="javascript:alert(1)",
        )
        self.assertEqual(cfg_bad.public_url, "")
        self.assertEqual(cfg_bad.public_host, "")

        # Bez SERVIS_HUB_PUBLIC_URL u env-u, podrazumevano se koristi javni domen
        prev_env = os.environ.pop("SERVIS_HUB_PUBLIC_URL", None)
        try:
            cfg_def = HubConfig(
                base_dir=self.tmp_dir,
                storage_dir=os.path.join(self.tmp_dir, "s3"),
                logs_dir=os.path.join(self.tmp_dir, "l3"),
            )
            self.assertEqual(cfg_def.public_url, "https://wis.ig-systems.rs")
            self.assertEqual(cfg_def.public_host, "wis.ig-systems.rs")

            cfg_off = HubConfig(
                base_dir=self.tmp_dir,
                storage_dir=os.path.join(self.tmp_dir, "s4"),
                logs_dir=os.path.join(self.tmp_dir, "l4"),
                public_url="",
            )
            self.assertEqual(cfg_off.public_url, "")
        finally:
            if prev_env is not None:
                os.environ["SERVIS_HUB_PUBLIC_URL"] = prev_env

    def test_02_lan_open_and_public_gate_enforced(self):
        base, _ = self._start_server()

        # LAN zahtev bez CF headera prolazi bez prijave i dobija public_url
        st, _, body = self._request(f"{base}/api/status")
        self.assertEqual(st, 200)
        data = json.loads(body)
        self.assertEqual(data.get("public_url"), "https://wis.ig-systems.rs")
        self.assertEqual(data["server_vitals"].get("public_url"), "https://wis.ig-systems.rs")

        st_h, _, body_h = self._request(f"{base}/api/health")
        self.assertEqual(st_h, 200)
        self.assertEqual(json.loads(body_h).get("public_url"), "https://wis.ig-systems.rs")

        # Javni zahtev (CF-Connecting-IP) bez prijave: QR link -> 302 na /auth/login
        cf_hdr = {"CF-Connecting-IP": "1.2.3.4", "Host": "wis.ig-systems.rs"}
        st_qr, hdrs_qr, _ = self._request(f"{base}/device/PF4C87T7", headers=cf_hdr)
        self.assertEqual(st_qr, 302)
        self.assertEqual(hdrs_qr.get("Location"), "/auth/login?next=%2Fdevice%2FPF4C87T7")

        # Javni API zahtevi bez prijave -> 401
        for ep in ("/api/devices", "/api/reports", "/api/status"):
            st_api, _, _ = self._request(f"{base}{ep}", headers=cf_hdr)
            self.assertEqual(st_api, 401, f"{ep} mora vratiti 401 preko javnog proxyja")

        # Login stranica dostupna javno
        st_lg, _, body_lg = self._request(f"{base}/auth/login?next=%2Fdevice%2FPF4C87T7", headers=cf_hdr)
        self.assertEqual(st_lg, 200)
        self.assertIn("Serviserski token", body_lg)
        self.assertIn("/auth/login", body_lg)

        # Pogrešan token -> 401
        bad_form = urllib.parse.urlencode({"token": "wrong", "next": "/device/PF4C87T7"}).encode("utf-8")
        st_bad, _, body_bad = self._request(
            f"{base}/auth/login",
            method="POST",
            headers={**cf_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            data=bad_form,
        )
        self.assertEqual(st_bad, 401)
        self.assertIn("Neispravan serviserski token", body_bad)

        # Ispravan token + open-redirect pokušaj -> 303 na '/' + siguran cookie
        evil_form = urllib.parse.urlencode({"token": "servis-secret-99", "next": "//evil.example/x"}).encode("utf-8")
        st_ok, hdrs_ok, _ = self._request(
            f"{base}/auth/login",
            method="POST",
            headers={**cf_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            data=evil_form,
        )
        self.assertEqual(st_ok, 303)
        self.assertEqual(hdrs_ok.get("Location"), "/")
        set_cookie = hdrs_ok.get("Set-Cookie", "")
        self.assertIn("wishub_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Secure", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)

        cookie_pair = set_cookie.split(";", 1)[0]
        auth_hdr = {**cf_hdr, "Cookie": cookie_pair}

        # Sa validnom sesijom javni zahtevi rade
        st_d, _, body_d = self._request(f"{base}/api/devices", headers=auth_hdr)
        self.assertEqual(st_d, 200)
        self.assertIn("TK-PF4C87T7", body_d)

        st_r, _, _ = self._request(f"{base}/api/reports", headers=auth_hdr)
        self.assertEqual(st_r, 200)

        st_q, hdrs_q, _ = self._request(f"{base}/device/PF4C87T7", headers=auth_hdr)
        self.assertEqual(st_q, 302)
        self.assertEqual(hdrs_q.get("Location"), "/?device=PF4C87T7&tab=overview")

        # Lažirani cookie -> odbijen
        st_fake, _, _ = self._request(f"{base}/api/devices", headers={**cf_hdr, "Cookie": "wishub_session=9999999999.deadbeef"})
        self.assertEqual(st_fake, 401)

    def test_02b_report_lookup_by_canonical_device_id_and_serial(self):
        base, cfg = self._start_server()
        rep_path = os.path.join(cfg.reports_dir, "report_1H854706K1_20261224_163839.json")
        with open(rep_path, "w", encoding="utf-8") as f:
            json.dump({"device_id": "TK-LAPTOP-1H854706K1", "serial_number": "1H854706K1", "hw": {"model": "HP OMEN 16"}}, f)
        for probe in ("1H854706K1", "TK-LAPTOP-1H854706K1"):
            st, _, body = self._request(f"{base}/api/devices/{probe}/report")
            self.assertEqual(st, 200, f"Report lookup pao za {probe}")
            self.assertEqual(json.loads(body)["hw"]["model"], "HP OMEN 16")

    def test_03_rate_limit_and_fail_closed_without_admin_token(self):
        base, _ = self._start_server()
        cf_hdr = {"CF-Connecting-IP": "9.9.9.9", "Host": "wis.ig-systems.rs", "Content-Type": "application/x-www-form-urlencoded"}
        bad_form = urllib.parse.urlencode({"token": "nope", "next": "/"}).encode("utf-8")
        for i in range(10):
            st, _, _ = self._request(f"{base}/auth/login", method="POST", headers=cf_hdr, data=bad_form)
            self.assertEqual(st, 401)
        st_11, _, _ = self._request(f"{base}/auth/login", method="POST", headers=cf_hdr, data=bad_form)
        self.assertEqual(st_11, 429)

        # Fail-closed kad admin_token nije podešen
        base_no_tok, _ = self._start_server(admin_token="")
        st_fc, _, _ = self._request(f"{base_no_tok}/api/devices", headers={"CF-Connecting-IP": "1.2.3.4", "Host": "wis.ig-systems.rs"})
        self.assertEqual(st_fc, 503)

    def test_04_offline_qr_svg_generator(self):
        if not shutil.which("node"):
            self.skipTest("Node nije dostupan.")
        core_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "servishub", "web", "static", "js", "core.js")
        script = f"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const noop = () => {{}};
const el = () => ({{ classList: {{ add: noop, remove: noop, toggle: noop }}, style: {{}}, setAttribute: noop, getAttribute: () => null, addEventListener: noop, innerHTML: '', textContent: '', querySelectorAll: () => [] }});
const ctx = {{
  console,
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval,
  TextEncoder,
  window: {{ location: {{ origin: 'http://192.168.170.254:8080' }}, localStorage: {{ getItem: () => null, setItem: noop }}, sessionStorage: {{ getItem: () => '', setItem: noop, removeItem: noop }}, setInterval: () => 0, addEventListener: noop }},
  document: {{ readyState: 'loading', documentElement: el(), addEventListener: noop, getElementById: el, querySelectorAll: () => [], createElement: el }},
}};
ctx.window.document = ctx.document;
ctx.localStorage = ctx.window.localStorage;
ctx.sessionStorage = ctx.window.sessionStorage;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(core_path)}, 'utf8'), ctx);
const WIS = ctx.window.WIS;
assert.equal(typeof WIS.renderQrSvg, 'function');
assert.equal(typeof WIS.getDeviceQrUrl, 'function');
WIS.state.publicUrl = 'https://wis.ig-systems.rs';
const url = WIS.getDeviceQrUrl({{ serial_number: 'PF4C87T7' }}, 'karton');
assert.equal(url, 'https://wis.ig-systems.rs/karton/PF4C87T7');
const svg = WIS.renderQrSvg(url, 156);
assert.match(svg, /^<svg /);
assert.ok(svg.includes('viewBox="0 0 '));
assert.ok(!svg.includes('NaN') && !svg.includes('undefined'));
const m = svg.match(/viewBox="0 0 (\\d+) (\\d+)"/);
assert.ok(m && m[1] === m[2]);
const dim = parseInt(m[1], 10);
assert.ok(dim >= 29 && dim <= 65, 'Očekivana QR dimenzija sa quiet zonom: ' + dim);
const mods = (svg.match(/h1v1h-1z/g) || []).length;
assert.ok(mods > 150, 'Premalo crnih QR modula: ' + mods);
console.log('QR_OK dim=' + dim + ' modules=' + mods);
"""
        res = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
        self.assertIn("QR_OK", res.stdout)

    def test_05_label_specs_and_peripherals_parity_with_real_reports(self):
        if not shutil.which("node"):
            self.skipTest("Node nije dostupan.")
        cockpit_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "servishub", "web", "static", "js", "cockpit.js")
        script = f"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const noop = () => {{}};
const el = () => ({{ classList: {{ add: noop, remove: noop, toggle: noop }}, style: {{}}, setAttribute: noop, getAttribute: () => null, addEventListener: noop, innerHTML: '', textContent: '', querySelectorAll: () => [] }});
const ctx = {{
  console,
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval,
  window: {{ addEventListener: noop, WIS: {{ state: {{ devices: {{}} }}, deviceIsCompleted: () => false, deviceLiveStatus: () => '', escapeHtml: (s) => String(s || '') }} }},
  document: {{ addEventListener: noop, getElementById: el, querySelectorAll: () => [] }},
}};
ctx.window.document = ctx.document;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(cockpit_path)}, 'utf8'), ctx);
const fn = ctx.window.CockpitUI.extractLabelSpecsAndPeripherals;

// Realni HP ProBook 450 G6 karton (kineski hw.battery, bez hw.gpu, hwtest ima auto_gpu/auto_battery/fingerprint PASS)
const hpDev = {{
  hw: {{
    cpu: 'Intel(R) Core(TM) i5-8265U CPU @ 1.60GHz',
    ram: '16 GB DDR4 3200 MHz',
    disk: 'BC711 NVMe SK hynix 256GB (256 GB)',
    battery: '正在充电 (AC 适配器)',
    display: '15.6" FHD IPS @ 60 Hz',
    backlit_keyboard: 'Nije potvrđeno (provera u Fazi 5)'
  }}
}};
const hpRep = {{
  hwtest: {{
    tests: [
      {{ id: 'auto_gpu', status: 'PASS', details: {{ gpu_name: 'Intel(R) UHD Graphics 620', vram_mb: 1024, all_adapters: 'Intel(R) UHD Graphics 620 (驱动: 30.0.101.1404, Err: 0)' }} }},
      {{ id: 'auto_battery', status: 'PASS', details: {{ battery_present: true, health_percent: 99.1, wear_percent: 0.9 }} }},
      {{ id: 'keyboard', status: 'PASS', details: {{ backlight_passed: 'no_hardware' }} }},
      {{ id: 'fingerprint', status: 'PASS', details: {{}} }},
      {{ id: 'ir_camera', status: 'NOTAPPLICABLE', details: {{}} }}
    ]
  }}
}};
const r1 = fn(hpDev, hpRep);
const m1 = Object.fromEntries(r1.rows);
assert.equal(m1.CPU, 'Core i5-8265U');
assert.equal(m1.RAM, '16GB DDR4');
assert.equal(m1.Disk, '256GB');
assert.equal(m1.iGPU, 'UHD 620');
assert.equal(m1.Ekran, '15.6" FHD IPS');
assert.equal(m1.Baterija, '0.9%');
assert.deepEqual(Array.from(r1.peripherals), ['Otisak prsta']);
assert.equal(r1.needsReportHydration, false);

// Dual-GPU laptop + svetleća tastatura
const gamerDev = {{ hw: {{ cpu: 'AMD Ryzen 5 PRO 4650U with Radeon Graphics', ram: '32 GB DDR5 5600 MHz', disk: 'Kioxia 1024 GB' }} }};
const gamerRep = {{
  hwtest: {{
    tests: [
      {{ id: 'auto_gpu', status: 'PASS', details: {{ gpu_name: 'NVIDIA GeForce RTX 5060 Laptop GPU', vram_mb: 8151, all_adapters: 'Intel(R) Graphics (Drv: 32.0.101.8625, Err: 0) | NVIDIA GeForce RTX 5060 Laptop GPU (Drv: 32.0.15.9219, Err: 0)' }} }},
      {{ id: 'auto_battery', status: 'PASS', details: {{ battery_present: true, health_percent: 94.6 }} }},
      {{ id: 'keyboard', status: 'PASS', details: {{ backlight_passed: true }} }}
    ]
  }}
}};
const r2 = fn(gamerDev, gamerRep);
const m2 = Object.fromEntries(r2.rows);
assert.equal(m2.CPU, 'Ryzen 5 PRO 4650U');
assert.equal(m2.RAM, '32GB DDR5');
assert.equal(m2.Disk, '1TB');
assert.equal(m2.iGPU, 'Intel GPU');
assert.equal(m2.dGPU, 'RTX 5060 8GB');
assert.equal(m2.Baterija, '5.4%');
assert.deepEqual(Array.from(r2.peripherals), ['Svetleća tastatura']);

// Autopilot (1 red), Testovi (x/y bez NOTAPPLICABLE) i Programi (x/y)
const apFmt = ctx.window.CockpitUI.formatAutopilotCompact;
const tSum = ctx.window.CockpitUI.summarizeHwTests;
const aSum = ctx.window.CockpitUI.summarizeApps;

const apFree = apFmt({{ autopilot: {{ binary_verdict: 'NEMA_AUTOPILOT', confirmed_free: true }} }});
assert.equal(apFree.label, 'Nema');
assert.equal(apFree.tenant, '');
assert.equal(apFree.badgeClass, 'badge-success');

const apLocked = apFmt({{ autopilot: {{ is_locked: true, binary_verdict: 'IMA_AUTOPILOT', tenant_domain: 'contoso.com' }} }});
assert.equal(apLocked.label, 'Ima');
assert.equal(apLocked.tenant, 'contoso.com');
assert.equal(apLocked.badgeClass, 'badge-danger');

const ts1 = tSum({{}}, hpRep);
assert.equal(ts1.passed, 4);
assert.equal(ts1.total, 4);
assert.equal(ts1.na, 1);
assert.equal(ts1.badgeClass, 'badge-success');

const asWarn = aSum({{ apps: {{ DotNet: 'OK', Chrome: 'OK', WinRAR: 'OK', Acrobat: 'OK', Office: 'OK', BatteryBar: 'OK', License: 'WARN', Shortcuts: 'OK' }} }}, null);
assert.equal(asWarn.passed, 7);
assert.equal(asWarn.total, 8);
assert.equal(asWarn.warnings, 1);
assert.equal(asWarn.badgeClass, 'badge-warning');

const asAll = aSum({{ apps: {{ A: 'OK', B: 'OK', C: 'OK', D: 'OK', E: 'OK', F: 'OK', G: 'OK' }} }}, null);
assert.equal(asAll.passed, 7);
assert.equal(asAll.total, 7);
assert.equal(asAll.badgeClass, 'badge-success');
console.log('SPECS_PARITY_OK');
"""
        res = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
        self.assertIn("SPECS_PARITY_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
