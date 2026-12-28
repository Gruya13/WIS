"""
tests.test_reports_archive_api
==============================
Integracioni i jedinični testovi za nove backend tačke uvedene u WIS-TASK-282:
- `list_archived_reports` direktno i preko `GET /api/reports` (spajanje diska i FleetStore-a,
  deduplikacija po SN/device_id, `report_file` kao basename, ignorisanje nevalidnog JSON-a,
  `q` pretraga, svi `status` filteri: ready/warning/fail/agy/autopilot, `counts`, `limit`).
- `GET /api/status` i `GET /api/health` polje `server_vitals` (uptime, portovi,
  `auth_required`, `admin_authenticated` False bez tokena / True sa validnim tokenom bez 401,
  `fleet_counts`, `storage` direktorijumi, očuvana stara polja).
- `POST /api/fleet/command` sa `device_ids` (pogađa samo izabrane uređaje, nevalidan -> 400).
- Bezbedno serviranje `/static/css/tokens.css`, `/static/js/core.js` i blokada path traversala.
"""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

from servishub.config import HubConfig
from servishub.handlers import ServisHubHandler
from servishub.reports import list_archived_reports
from servishub.telemetry import FleetStore
from servishub.version import RELEASE_STATUS, VERSION


def _http_get(url: str, headers: dict = None):
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        try:
            return err.code, dict(err.headers.items()), err.read()
        finally:
            err.close()


def _http_post_json(url: str, payload: dict, headers: dict = None):
    data = json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Content-Length": str(len(data))}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            raw = err.read().decode("utf-8", errors="replace")
        finally:
            err.close()
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        return err.code, body


class TestReportsArchiveAndVitalsAPI(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="wis_reports_api_")
        self.reports_dir = os.path.join(self.tmp_dir, "reports")
        self.updates_dir = os.path.join(self.tmp_dir, "updates")
        self.driver_pool_dir = os.path.join(self.tmp_dir, "driver_pool")
        self.wis_dir = os.path.join(self.tmp_dir, "wis")
        self.logs_dir = os.path.join(self.tmp_dir, "logs")
        for d in (
            self.reports_dir,
            self.updates_dir,
            self.driver_pool_dir,
            self.wis_dir,
            self.logs_dir,
        ):
            os.makedirs(d, exist_ok=True)

        self.admin_token = "test-admin-token-282"
        self.cfg = HubConfig(
            host="127.0.0.1",
            port=0,
            base_dir=self.tmp_dir,
            storage_dir=self.tmp_dir,
            logs_dir=self.logs_dir,
            updates_dir=self.updates_dir,
            admin_token=self.admin_token,
            allow_unauthenticated_lan=False,
        )
        # Osiguraj atribute putanja koje /api/status čita za storage vitals
        self.cfg.reports_dir = self.reports_dir
        self.cfg.driver_pool_dir = self.driver_pool_dir
        self.cfg.wis_dir = self.wis_dir

        # Dodaj jedan test fajl u updates_dir radi provere size_bytes > 0
        with open(os.path.join(self.updates_dir, "sample.msu"), "wb") as fh:
            fh.write(b"X" * 1024)

        self._seed_reports_and_fleet()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _seed_reports_and_fleet(self):
        now = time.time()
        # 1. READY karton na disku (Lenovo ThinkPad T14)
        self.ready_report = {
            "device_id": "TK-READY",
            "computer_name": "TK-READY",
            "serial_number": "SN-READY-001",
            "manufacturer": "Lenovo",
            "model": "ThinkPad T14",
            "timestamp": now - 60,
            "status": "COMPLETED",
            "deployment_status": "READY",
            "status_label": "Zavrseno",
            "diagnostics_status": "OK",
            "cooling_verified": True,
            "max_cpu_temp_c": 71,
            "duration_sec": 615,
            "hwtest": {
                "summary": {"pass": 10, "fail": 0, "skip": 0, "overall": "PASS"}
            },
            "autopilot": {
                "binary_verdict": "NEMA_AUTOPILOT",
                "is_locked": False,
                "confirmed_free": True,
                "status_level": "OK",
            },
            "smart": {"category": "HEALTHY", "ssd_health": 99},
            "warranty": {"in_warranty": True, "status_label": "U Garanciji"},
        }
        with open(os.path.join(self.reports_dir, "20261224_TK-READY.json"), "w", encoding="utf-8") as fh:
            json.dump(self.ready_report, fh)

        # 2. WARNING + AUTOPILOT zaključan karton na disku (Dell Latitude 5430)
        self.warn_ap_report = {
            "device_id": "TK-AP",
            "computer_name": "TK-AP",
            "serial_number": "SN-AP-002",
            "manufacturer": "Dell",
            "model": "Latitude 5430",
            "timestamp": now - 120,
            "status_label": "Upozorenje",
            "autopilot": {
                "binary_verdict": "IMA_AUTOPILOT",
                "is_locked": True,
                "status_level": "CRITICAL",
                "tenant_domain": "contoso.onmicrosoft.com",
            },
            "hwtest": {
                "summary": {"pass": 8, "fail": 0, "skip": 2, "overall": "PASS_WITH_SKIP"}
            },
        }
        with open(os.path.join(self.reports_dir, "20261224_TK-AP.json"), "w", encoding="utf-8") as fh:
            json.dump(self.warn_ap_report, fh)

        # 3. FAIL + AGY karton na disku (HP EliteBook 840)
        self.fail_agy_report = {
            "device_id": "TK-FAIL",
            "computer_name": "TK-FAIL",
            "serial_number": "SN-FAIL-003",
            "manufacturer": "HP",
            "model": "EliteBook 840 G9",
            "timestamp": now - 180,
            "status": "FAILED",
            "status_label": "Kvar (AGY)",
            "hwtest": {
                "summary": {"pass": 5, "fail": 2, "skip": 0, "overall": "FAIL"}
            },
        }
        with open(os.path.join(self.reports_dir, "20261224_TK-FAIL.json"), "w", encoding="utf-8") as fh:
            json.dump(self.fail_agy_report, fh)

        # 4. Nevalidan JSON fajl koji mora biti tiho ignorisan
        with open(os.path.join(self.reports_dir, "corrupted_bad.json"), "w", encoding="utf-8") as fh:
            fh.write("{nevalidan json [[[")

        # 5. Aktivni uređaji u FleetStore-u:
        #    - Jedan DUPLIKAT po SN (SN-READY-001) sa drugim imenom (DESKTOP-DUP)
        #    - Dva nova online uređaja za bulk command testove (još nezavršeni -> NEEDS_SERVICE/warning)
        self.fleet_dict = {
            "DESKTOP-DUP": {
                "device_id": "DESKTOP-DUP",
                "computer_name": "DESKTOP-DUP",
                "serial_number": "SN-READY-001",
                "manufacturer": "Lenovo",
                "model": "ThinkPad T14",
                "phase": 6,
                "status": "COMPLETED",
                "status_label": "Zavrseno",
                "is_online": True,
                "last_seen": now,
            },
            "TK-LIVE-A": {
                "device_id": "TK-LIVE-A",
                "computer_name": "TK-LIVE-A",
                "serial_number": "SN-LIVE-A",
                "manufacturer": "Fujitsu",
                "model": "Lifebook U7412",
                "phase": 3,
                "status_label": "Aktivno",
                "is_online": True,
                "last_seen": now,
            },
            "TK-LIVE-B": {
                "device_id": "TK-LIVE-B",
                "computer_name": "TK-LIVE-B",
                "serial_number": "SN-LIVE-B",
                "manufacturer": "Microsoft",
                "model": "Surface Laptop 5",
                "phase": 4,
                "status_label": "Aktivno",
                "is_online": True,
                "last_seen": now,
            },
        }

    def _start_server(self):
        store = FleetStore(
            live_logs_dir=self.cfg.live_logs_dir,
            reports_dir=self.cfg.reports_dir,
        )
        # Ubaci žive uređaje preko zvaničnog record_heartbeat toka
        for rec in self.fleet_dict.values():
            store.record_heartbeat(
                {
                    "computer_name": rec["computer_name"],
                    "serial_number": rec["serial_number"],
                    "manufacturer": rec["manufacturer"],
                    "model": rec["model"],
                    "phase": rec["phase"],
                    "status": rec.get("status", "IN_PROGRESS"),
                    "status_label": rec["status_label"],
                },
                client_ip="127.0.0.1",
            )

        class _BoundHandler(ServisHubHandler):
            pass

        _BoundHandler.config = self.cfg
        _BoundHandler.fleet_store = store
        _BoundHandler.start_time = time.time() - 42

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _BoundHandler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        def _cleanup():
            httpd.shutdown()
            httpd.server_close()

        self.addCleanup(_cleanup)
        return httpd.server_address[1], store

    def test_01_list_archived_reports_direct_dedup_and_filters(self):
        res = list_archived_reports(
            reports_dir=self.reports_dir,
            fleet_devices=self.fleet_dict,
        )
        self.assertEqual(res["status"], "ok")
        # 3 diska + 2 jedinstvena iz memorije (DESKTOP-DUP dedupliciran sa TK-READY po SN-READY-001)
        self.assertEqual(res["total"], 5)
        self.assertEqual(res["counts"]["all"], 5)
        self.assertEqual(res["counts"]["ready"], 1)
        # TK-AP (zaključan Autopilot) + TK-LIVE-A + TK-LIVE-B (nezavršeni -> NEEDS_SERVICE)
        self.assertEqual(res["counts"]["warning"], 3)
        self.assertEqual(res["counts"]["fail"], 1)
        self.assertEqual(res["counts"]["agy"], 1)
        self.assertEqual(res["counts"]["autopilot"], 1)

        # Deduplicirani zapis mora imati report_file kao čist basename
        ready_items = [it for it in res["items"] if it["serial"] == "SN-READY-001"]
        self.assertEqual(len(ready_items), 1)
        self.assertEqual(ready_items[0]["report_file"], "20261224_TK-READY.json")
        self.assertNotIn(os.sep, ready_items[0]["report_file"])
        self.assertTrue(ready_items[0]["has_report"])
        self.assertTrue(ready_items[0]["is_online"])

        # Pretraga po q
        q_res = list_archived_reports(
            reports_dir=self.reports_dir,
            fleet_devices=self.fleet_dict,
            query="Latitude",
        )
        self.assertEqual(len(q_res["items"]), 1)
        self.assertEqual(q_res["items"][0]["serial"], "SN-AP-002")

        # Svaki status filter
        for status_key, expected_sns in (
            ("ready", {"SN-READY-001"}),
            ("warning", {"SN-AP-002", "SN-LIVE-A", "SN-LIVE-B"}),
            ("fail", {"SN-FAIL-003"}),
            ("agy", {"SN-FAIL-003"}),
            ("autopilot", {"SN-AP-002"}),
        ):
            f_res = list_archived_reports(
                reports_dir=self.reports_dir,
                fleet_devices=self.fleet_dict,
                status_filter=status_key,
            )
            self.assertEqual(
                {it["serial"] for it in f_res["items"]},
                expected_sns,
                f"Filter '{status_key}' vratio neočekivane rezultate",
            )

        # Limit ograničava broj vraćenih stavki, ali counts ostaju za ceo skup
        lim_res = list_archived_reports(
            reports_dir=self.reports_dir,
            fleet_devices=self.fleet_dict,
            limit=2,
        )
        self.assertEqual(len(lim_res["items"]), 2)
        self.assertEqual(lim_res["counts"]["all"], 5)

    def test_02_http_get_api_reports(self):
        port, _ = self._start_server()
        base = f"http://127.0.0.1:{port}"

        code, _, raw = _http_get(f"{base}/api/reports")
        self.assertEqual(code, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["total"], 5)
        self.assertIn("counts", data)
        for item in data["items"]:
            rf = item.get("report_file", "")
            self.assertEqual(rf, os.path.basename(rf))

        qs = urllib.parse.urlencode({"q": "EliteBook", "status": "fail", "limit": 10})
        code, _, raw = _http_get(f"{base}/api/reports?{qs}")
        self.assertEqual(code, 200)
        filtered = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(filtered["items"]), 1)
        self.assertEqual(filtered["items"][0]["serial"], "SN-FAIL-003")

    def test_03_status_and_health_server_vitals(self):
        port, _ = self._start_server()
        base = f"http://127.0.0.1:{port}"

        for endpoint in ("/api/status", "/api/health"):
            # Bez admin tokena: NIKAD 401, admin_authenticated=False
            code, _, raw = _http_get(f"{base}{endpoint}")
            self.assertEqual(code, 200, f"{endpoint} bez tokena mora vratiti 200")
            body = json.loads(raw.decode("utf-8"))
            self.assertEqual(body["status"], "ok")
            self.assertEqual(body["version"], VERSION)
            self.assertEqual(body["release_status"], RELEASE_STATUS)
            self.assertIn("uptime_sec", body)
            self.assertIn("disk_usage", body)
            self.assertIn("low_disk_warning", body)
            self.assertIn("critical_disk_warning", body)

            vitals = body.get("server_vitals")
            self.assertIsInstance(vitals, dict)
            self.assertGreaterEqual(vitals["uptime_sec"], 0)
            self.assertEqual(vitals["http_port"], port)
            self.assertIsInstance(vitals["udp_port"], int)
            self.assertTrue(vitals["auth_required"])
            self.assertFalse(vitals["admin_authenticated"])

            fc = vitals["fleet_counts"]
            # FleetStore učitava 3 kartona sa diska + 2 nova online uređaja (DESKTOP-DUP dedupliciran po SN-READY-001)
            self.assertEqual(fc["total"], 5)
            self.assertEqual(fc["active"], 2)
            self.assertEqual(fc["done"], 1)
            self.assertGreaterEqual(fc["agy"], 1)

            st = vitals["storage"]
            for key in ("updates_dir", "driver_pool_dir", "reports_dir", "wis_dir"):
                self.assertIn(key, st)
                self.assertTrue(st[key]["exists"])
                self.assertIsInstance(st[key]["size_bytes"], int)
            self.assertGreaterEqual(st["updates_dir"]["size_bytes"], 1024)

            # Sa validnim admin tokenom: admin_authenticated=True
            code_auth, _, raw_auth = _http_get(
                f"{base}{endpoint}",
                headers={"X-ServisHub-Token": self.admin_token},
            )
            self.assertEqual(code_auth, 200)
            body_auth = json.loads(raw_auth.decode("utf-8"))
            self.assertTrue(body_auth["server_vitals"]["admin_authenticated"])

    def test_04_fleet_command_device_ids_filtering_and_validation(self):
        port, store = self._start_server()
        base = f"http://127.0.0.1:{port}"
        hdrs = {"X-ServisHub-Admin-Token": self.admin_token}

        # Cilja samo TK-LIVE-A
        code, body = _http_post_json(
            f"{base}/api/fleet/command",
            {"action": "retry_phase", "params": {}, "device_ids": ["TK-LIVE-A"]},
            headers=hdrs,
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["matched_devices"], ["TK-LIVE-A"])

        # Proveri da TK-LIVE-B nije dobio komandu
        pending_a = store.get_pending_commands("TK-LIVE-A")
        pending_b = store.get_pending_commands("TK-LIVE-B")
        self.assertEqual(len(pending_a), 1)
        self.assertEqual(len(pending_b), 0)

        # Nevalidan device_ids -> HTTP 400
        for bad_ids in ("TK-LIVE-A", [123], [""], {"a": 1}):
            bad_code, _ = _http_post_json(
                f"{base}/api/fleet/command",
                {"action": "retry_phase", "params": {}, "device_ids": bad_ids},
                headers=hdrs,
            )
            self.assertEqual(
                bad_code,
                400,
                f"Očekivan 400 za nevalidan device_ids={bad_ids!r}",
            )

    def test_05_static_modular_assets_and_path_traversal_blocked(self):
        port, _ = self._start_server()
        base = f"http://127.0.0.1:{port}"

        code_css, hdrs_css, body_css = _http_get(f"{base}/static/css/tokens.css")
        self.assertEqual(code_css, 200)
        self.assertIn("text/css", hdrs_css.get("Content-Type", ""))
        self.assertIn(b"--", body_css)

        code_js, hdrs_js, body_js = _http_get(f"{base}/static/js/core.js")
        self.assertEqual(code_js, 200)
        self.assertIn("javascript", hdrs_js.get("Content-Type", ""))
        self.assertIn(b"WIS_ICONS", body_js)

        # Path traversal mora biti blokiran (403 ili 404)
        for bad_path in (
            "/static/css/../../config.py",
            "/static/js/../../config.py",
            "/static/css/%2e%2e/%2e%2e/config.py",
            "/static/css/..%5c..%5cconfig.py",
        ):
            code_bad, _, _ = _http_get(f"{base}{bad_path}")
            self.assertIn(
                code_bad,
                (403, 404),
                f"Path traversal nije blokiran za {bad_path}: HTTP {code_bad}",
            )


if __name__ == "__main__":
    unittest.main()
