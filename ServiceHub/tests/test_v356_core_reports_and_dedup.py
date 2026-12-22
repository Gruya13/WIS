"""
tests.test_v356_core_reports_and_dedup
======================================
Testovi za WIS v3.5.6 / ServiceHub v3.7.3 jezgro (Faza 5 i Faza 2):
- IMP-131: Dedup završnih JSON kartona po `install_session_id` (handlers + telemetry)
           i deduplikacija u `benchmark.py` (po `install_session_id` + fallback `(serial_number, dan)` <= 600s).
- IMP-116: Izuzimanje eksternih AGY foldera (`Servisiran (AGY)`, `U Dijagnostici (AGY)`, `Kvar (AGY)`)
           i podfoldera sa `DEVICE_INFO.json` iz `total_installations` u `benchmark.py`.
- IMP-130: Potpuna `BrokenPipeError` / `ConnectionResetError` / `TimeoutError` zaštita
           u `_send_json`, `_stream_file` i `_stream_packages_tar` (uključujući `end_headers()`).
- IMP-126: P5 mikro-bundle `GET /api/drivers/pool/bundle/<model>?hwids=hwid1,hwid2,...`.
- IMP-123: Ignorisanje loopback IP adresa (`127.0.0.1`, `::1`, `0.0.0.0`) pri ažuriranju `ip` / `network.ip` / `client_ip`.
"""

import io
import json
import os
import shutil
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

from servishub.benchmark import compute_fleet_benchmark_summary
from servishub.config import HubConfig, active_config
from servishub.drivers.pool import DriverPoolManager
from servishub.handlers import ServisHubHandler
from servishub.telemetry import (
    FleetStore,
    is_ignored_loopback_ip,
    merge_session_report_payloads,
)


def _create_dummy_driver_tar(out_tar_path: str, folder_name: str, inf_name: str, hwid: str, payload_size: int = 2048):
    """Kreira validan minimalni .tar paket sa .inf i .sys fajlom za DriverPoolManager."""
    inf_content = (
        "[Version]\n"
        "Signature=\"$WINDOWS NT$\"\n"
        "Class=Net\n"
        "ClassGuid={4d36e972-e325-11ce-bfc1-08002be10318}\n"
        "Provider=%Mfg%\n"
        "DriverVer=01/15/2026,10.0.26100.100\n"
        "\n"
        "[Manufacturer]\n"
        "%Mfg%=Models,NTamd64\n"
        "\n"
        "[Models.NTamd64]\n"
        f"%DevDesc%=InstallSec, {hwid}\n"
        "\n"
        "[InstallSec]\n"
        "CopyFiles=DrvFiles\n"
        "\n"
        "[Strings]\n"
        "Mfg=\"TestVendor\"\n"
        f"DevDesc=\"Test Device {folder_name}\"\n"
    ).encode("utf-8")
    sys_content = b"MZ" + (folder_name.encode("ascii", errors="ignore") * ((payload_size // max(1, len(folder_name))) + 1))[:payload_size]

    with tarfile.open(out_tar_path, "w") as tf:
        ti_inf = tarfile.TarInfo(name=f"{folder_name}/{inf_name}")
        ti_inf.size = len(inf_content)
        tf.addfile(ti_inf, io.BytesIO(inf_content))

        ti_sys = tarfile.TarInfo(name=f"{folder_name}/{inf_name[:-4]}.sys")
        ti_sys.size = len(sys_content)
        tf.addfile(ti_sys, io.BytesIO(sys_content))


class _FailingWriteHandler(ServisHubHandler):
    """Stub handler bez pravog socket-a za direktno testiranje BrokenPipeError/ConnectionResetError/TimeoutError."""

    def __init__(self, fail_stage: str, exc_cls):
        self.fail_stage = fail_stage
        self.exc_cls = exc_cls
        self.headers = {}
        self.wfile = io.BytesIO()
        self.close_connection = False
        self.called = []

    def send_response(self, code, message=None):
        self.called.append(("send_response", code))
        if self.fail_stage == "send_response":
            raise self.exc_cls("simulated failure in send_response")

    def send_header(self, keyword, value):
        self.called.append(("send_header", keyword))
        if self.fail_stage == "send_header":
            raise self.exc_cls("simulated failure in send_header")

    def end_headers(self):
        self.called.append(("end_headers",))
        if self.fail_stage == "end_headers":
            raise self.exc_cls("simulated failure in end_headers")


class _FailingWfile:
    def __init__(self, fail_on: str, exc_cls):
        self.fail_on = fail_on
        self.exc_cls = exc_cls
        self.written = bytearray()

    def write(self, data):
        if self.fail_on == "write":
            raise self.exc_cls("simulated failure in wfile.write")
        self.written.extend(data)
        return len(data)

    def flush(self):
        if self.fail_on == "flush":
            raise self.exc_cls("simulated failure in wfile.flush")


class TestV356CoreReportsAndDedup(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="wis_v356_core_")
        self.orig_base = active_config.base_dir
        active_config.base_dir = self.tmp_dir
        self._servers = []
        self._prev_handler_attrs = {
            "config": ServisHubHandler.config,
            "fleet_store": ServisHubHandler.fleet_store,
            "driver_pool_mgr": getattr(ServisHubHandler, "driver_pool_mgr", None),
            "driver_cache_mgr": ServisHubHandler.driver_cache_mgr,
            "ms_catalog_scraper": ServisHubHandler.ms_catalog_scraper,
            "payload_mgr": ServisHubHandler.payload_mgr,
        }

    def tearDown(self):
        for srv in self._servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        active_config.base_dir = self.orig_base
        for k, v in self._prev_handler_attrs.items():
            setattr(ServisHubHandler, k, v)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _start_server(self, cfg: HubConfig, pool_mgr=None):
        store = FleetStore(live_logs_dir=cfg.live_logs_dir, reports_dir=cfg.reports_dir)
        ServisHubHandler.config = cfg
        ServisHubHandler.fleet_store = store
        ServisHubHandler.driver_pool_mgr = pool_mgr
        ServisHubHandler.driver_cache_mgr = None
        ServisHubHandler.ms_catalog_scraper = None
        ServisHubHandler.payload_mgr = None

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), ServisHubHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self._servers.append(httpd)
        return port, store

    def _http_request(self, port: int, method: str, path: str, payload=None):
        url = f"http://127.0.0.1:{port}{path}"
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers.items()), raw
        except urllib.error.HTTPError as he:
            try:
                raw = he.read()
                return he.code, dict(he.headers.items()), raw
            finally:
                he.close()

    def _http_json(self, port: int, method: str, path: str, payload=None):
        st, hdrs, raw = self._http_request(port, method, path, payload=payload)
        return st, hdrs, json.loads(raw.decode("utf-8"))

    # =========================================================================
    # 1. IMP-131: Dedup završnih JSON kartona po install_session_id
    # =========================================================================

    def test_01_imp131_report_then_lifecycle_complete_updates_same_file_no_duplicate(self):
        """
        POST /api/devices/<id>/report pa zatim POST /api/lifecycle (COMPLETED sa dur=None, handover_ready=None)
        za isti install_session_id (čak i >45s kasnije) mora atomski ažurirati ISTI fajl bez pravljenja report_*.json!
        """
        cfg = HubConfig(
            base_dir=self.tmp_dir,
            storage_dir=os.path.join(self.tmp_dir, "st_131a"),
            logs_dir=os.path.join(self.tmp_dir, "lg_131a"),
            allow_unauthenticated_lan=True,
        )
        port, store = self._start_server(cfg)

        sid = "SESSION-IMP131-001"
        st1, _, resp1 = self._http_json(port, "POST", "/api/devices/TK-LAPTOP-DEDUP1/report", {
            "device_id": "TK-LAPTOP-DEDUP1",
            "computer_name": "TK-LAPTOP-DEDUP1",
            "serial_number": "SNDEDUP001",
            "install_session_id": sid,
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 620,
            "duration_formatted": "10m 20s",
            "hw": {"manufacturer": "Lenovo", "model": "ThinkPad T14 Gen 4", "cpu": "i5-1345U"},
            "apps": {"Chrome": "OK", "Office": "OK"},
            "hwtest": {"status": "PASS", "summary": {"passed": 12, "failed": 0}},
            "autopilot": {"status": "CLEAR", "is_locked": False},
            "benchmark": {"total_phase_duration_sec": 620, "phase_durations_sec": {"Phase2": 210, "Phase4": 300}},
        })
        self.assertEqual(st1, 200)
        first_fn = resp1["json_file"]
        first_fp = os.path.join(cfg.reports_dir, first_fn)
        self.assertTrue(os.path.isfile(first_fp))

        # Simuliraj da je prošlo 90s (izvan starog 45s prozora!)
        old_mtime = time.time() - 90.0
        os.utime(first_fp, (old_mtime, old_mtime))
        store.fleet_devices["TK-LAPTOP-DEDUP1"]["_last_report_saved_ts"] = old_mtime

        # Stiže osiromašeni lifecycle COMPLETED za isti install_session_id
        st2, _, _ = self._http_json(port, "POST", "/api/lifecycle", {
            "event": "COMPLETED",
            "computer_name": "TK-LAPTOP-DEDUP1",
            "serial_number": "SNDEDUP001",
            "install_session_id": sid,
            "status": "COMPLETED",
            "duration_seconds": None,
            "handover_ready": None,
            "hwtest": None,
            "benchmark": None,
        })
        self.assertEqual(st2, 200)

        json_files = sorted(fn for fn in os.listdir(cfg.reports_dir) if fn.endswith(".json") and not fn.endswith(".tmp"))
        self.assertEqual(json_files, [first_fn], f"Očekivan tačno 1 kanonski JSON, dobijeno: {json_files}")

        with open(first_fp, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["install_session_id"], sid)
        self.assertEqual(saved["duration_seconds"], 620)
        self.assertEqual(saved["handover_ready"], True)
        self.assertEqual(saved["hwtest"]["status"], "PASS")
        self.assertEqual(saved["benchmark"]["phase_durations_sec"]["Phase2"], 210)
        self.assertIs(saved["autopilot"]["is_locked"], False)

    def test_02_imp131_lifecycle_first_then_multiple_reports_updates_single_canonical_file(self):
        """
        Kada prvo stigne lifecycle COMPLETED (sa dur=None, handover_ready=None), pa zatim više
        POST /api/devices/<id>/report poziva (uklj. i van 30-minutnog prozora!) za isti install_session_id:
        uvek se ažurira taj jedan kanonski fajl, preferirajući potpunije polje i noviji handover_ready.
        """
        cfg = HubConfig(
            base_dir=self.tmp_dir,
            storage_dir=os.path.join(self.tmp_dir, "st_131b"),
            logs_dir=os.path.join(self.tmp_dir, "lg_131b"),
            allow_unauthenticated_lan=True,
        )
        port, _ = self._start_server(cfg)

        sid = "SESSION-IMP131-002"
        st0, _, _ = self._http_json(port, "POST", "/api/lifecycle", {
            "event": "COMPLETED",
            "computer_name": "DESKTOP-PRE02",
            "serial_number": "SNDEDUP002",
            "install_session_id": sid,
            "duration_seconds": None,
            "handover_ready": None,
        })
        self.assertEqual(st0, 200)
        files_after_0 = [fn for fn in os.listdir(cfg.reports_dir) if fn.endswith(".json")]
        self.assertEqual(len(files_after_0), 1)
        canon_fn = files_after_0[0]
        canon_fp = os.path.join(cfg.reports_dir, canon_fn)

        # Pomeri mtime 2 sata unazad (> 1800s dedup_window_sec!) da testiramo čisti install_session_id match
        two_hours_ago = time.time() - 7200.0
        os.utime(canon_fp, (two_hours_ago, two_hours_ago))

        # 2. Stiže puni report sa dur=540, handover_ready=True, hwtest, benchmark
        st1, _, resp1 = self._http_json(port, "POST", "/api/devices/TK-LAPTOP-SNDEDUP002/report", {
            "device_id": "TK-LAPTOP-SNDEDUP002",
            "computer_name": "TK-LAPTOP-SNDEDUP002",
            "serial_number": "SNDEDUP002",
            "install_session_id": sid,
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 540,
            "hwtest": {"status": "PASS", "summary": {"passed": 10}},
            "benchmark": {"total_phase_duration_sec": 540, "phase_durations_sec": {"Phase2": 180}},
            "autopilot": {"status": "CLEAR", "is_locked": False},
        })
        self.assertEqual(st1, 200)
        self.assertEqual(resp1["json_file"], canon_fn)

        # 3. Stiže noviji report sa handover_ready=False, većim dur=585 i zaključanim autopilotom
        st2, _, resp2 = self._http_json(port, "POST", "/api/devices/TK-LAPTOP-SNDEDUP002/report", {
            "device_id": "TK-LAPTOP-SNDEDUP002",
            "computer_name": "TK-LAPTOP-SNDEDUP002",
            "serial_number": "SNDEDUP002",
            "install_session_id": sid,
            "status": "NEEDS_ATTENTION",
            "handover_ready": False,
            "duration_seconds": 585,
            "autopilot": {"status": "LOCKED", "is_locked": True, "tenant": "Acme Corp"},
            "benchmark": {"phase_durations_sec": {"Phase4": 260}},
        })
        self.assertEqual(st2, 200)
        self.assertEqual(resp2["json_file"], canon_fn)

        # 4. Stiže naknadni nekompletni retry (dur=0, handover_ready=None, hwtest={})
        st3, _, resp3 = self._http_json(port, "POST", "/api/devices/TK-LAPTOP-SNDEDUP002/report", {
            "device_id": "TK-LAPTOP-SNDEDUP002",
            "computer_name": "TK-LAPTOP-SNDEDUP002",
            "serial_number": "SNDEDUP002",
            "install_session_id": sid,
            "duration_seconds": 0,
            "handover_ready": None,
            "hwtest": {},
            "benchmark": {},
        })
        self.assertEqual(st3, 200)
        self.assertEqual(resp3["json_file"], canon_fn)

        all_json = [fn for fn in os.listdir(cfg.reports_dir) if fn.endswith(".json") and not fn.endswith(".tmp")]
        self.assertEqual(all_json, [canon_fn])

        with open(canon_fp, "r", encoding="utf-8") as f:
            final_data = json.load(f)
        self.assertEqual(final_data["duration_seconds"], 585)
        self.assertIs(final_data["handover_ready"], False)
        self.assertEqual(final_data["hwtest"]["summary"]["passed"], 10)
        self.assertIs(final_data["autopilot"]["is_locked"], True)
        self.assertEqual(final_data["benchmark"]["phase_durations_sec"]["Phase2"], 180)
        self.assertEqual(final_data["benchmark"]["phase_durations_sec"]["Phase4"], 260)

        # 5. Nova instalacija istog uređaja sa DRUGIM install_session_id kreira novi fajl!
        st4, _, resp4 = self._http_json(port, "POST", "/api/devices/TK-LAPTOP-SNDEDUP002/report", {
            "device_id": "TK-LAPTOP-SNDEDUP002",
            "computer_name": "TK-LAPTOP-SNDEDUP002",
            "serial_number": "SNDEDUP002",
            "install_session_id": "SESSION-IMP131-002-NEW",
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 410,
        })
        self.assertEqual(st4, 200)
        self.assertNotEqual(resp4["json_file"], canon_fn)
        all_json_2 = [fn for fn in os.listdir(cfg.reports_dir) if fn.endswith(".json") and not fn.endswith(".tmp")]
        self.assertEqual(len(all_json_2), 2)

    def test_03_imp131_benchmark_dedup_by_session_id_and_legacy_sn_day_600s(self):
        """
        benchmark.py deduplikuje istorijske fajlove:
        - 4 fajla za isti `install_session_id` -> 1 instalacija (sa potpunim poljima),
        - 2 različita `install_session_id` za isti SN -> 2 instalacije,
        - 2 legacy fajla bez `install_session_id` za isti (SN, dan) unutar <= 600s -> 1 instalacija,
        - 2 legacy fajla bez `install_session_id` za isti (SN, dan) na razmaku > 600s (puni izveštaji) -> 2 instalacije.
        """
        rdir = os.path.join(self.tmp_dir, "bench_dedup_131")
        os.makedirs(rdir, exist_ok=True)

        def _dump(fn, obj):
            with open(os.path.join(rdir, fn), "w", encoding="utf-8") as f:
                json.dump(obj, f)

        # Grupa 1: 4 fajla za isti install_session_id="SID-HIST-1" (uklj. report_<SN> sa dur=null, handover=null)
        _dump("report_SNH01_20261220_100000.json", {
            "computer_name": "DESKTOP-TMP1",
            "serial_number": "SNH01",
            "install_session_id": "SID-HIST-1",
            "status": "COMPLETED",
            "duration_seconds": None,
            "handover_ready": None,
            "timestamp": "2026-12-20T10:00:00+01:00",
        })
        _dump("20261220_100020_TK-LAPTOP-SNH01.json", {
            "device_id": "TK-LAPTOP-SNH01",
            "computer_name": "TK-LAPTOP-SNH01",
            "serial_number": "SNH01",
            "install_session_id": "SID-HIST-1",
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 600,
            "hw": {"manufacturer": "HP", "model": "EliteBook 840 G9"},
            "hwtest": {"status": "PASS"},
            "benchmark": {"total_phase_duration_sec": 600, "phase_durations_sec": {"Phase2": 200, "Phase4": 300}},
            "timestamp": "2026-12-20T10:00:20+01:00",
        })
        _dump("20261220_100130_TK-LAPTOP-SNH01.json", {
            "device_id": "TK-LAPTOP-SNH01",
            "computer_name": "TK-LAPTOP-SNH01",
            "serial_number": "SNH01",
            "install_session_id": "SID-HIST-1",
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 620,
            "benchmark": {"total_phase_duration_sec": 620},
            "timestamp": "2026-12-20T10:01:30+01:00",
        })
        _dump("report_SNH01_20261220_100200.json", {
            "computer_name": "TK-LAPTOP-SNH01",
            "serial_number": "SNH01",
            "install_session_id": "SID-HIST-1",
            "status": "COMPLETED",
            "duration_seconds": None,
            "handover_ready": None,
            "timestamp": "2026-12-20T10:02:00+01:00",
        })

        # Grupa 2: 2 različita install_session_id na istom SN -> 2 instalacije
        _dump("20261219_090000_TK-LAPTOP-SNH02.json", {
            "device_id": "TK-LAPTOP-SNH02",
            "serial_number": "SNH02",
            "install_session_id": "SID-HIST-2A",
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 500,
            "timestamp": "2026-12-19T09:00:00+01:00",
        })
        _dump("20261220_090000_TK-LAPTOP-SNH02.json", {
            "device_id": "TK-LAPTOP-SNH02",
            "serial_number": "SNH02",
            "install_session_id": "SID-HIST-2B",
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 480,
            "timestamp": "2026-12-20T09:00:00+01:00",
        })

        # Grupa 3: Legacy bez install_session_id, isti (SN, dan), razmak 180s <= 600s -> 1 instalacija
        _dump("report_SNLEG1_20261218_140000.json", {
            "computer_name": "DESKTOP-OLD1",
            "serial_number": "SNLEG1",
            "status": "COMPLETED",
            "duration_seconds": 0,
            "timestamp": "2026-12-18T14:00:00+01:00",
        })
        _dump("20261218_140300_TK-LAPTOP-SNLEG1.json", {
            "device_id": "TK-LAPTOP-SNLEG1",
            "computer_name": "TK-LAPTOP-SNLEG1",
            "serial_number": "SNLEG1",
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 400,
            "hw": {"manufacturer": "Lenovo", "model": "ThinkPad T14 Gen 3"},
            "timestamp": "2026-12-18T14:03:00+01:00",
        })

        # Grupa 4: Legacy bez install_session_id, isti (SN, dan), razmak 3h > 600s (2 pune instalacije) -> 2 instalacije
        _dump("20261218_080000_TK-LAPTOP-SNLEG2.json", {
            "device_id": "TK-LAPTOP-SNLEG2",
            "serial_number": "SNLEG2",
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 360,
            "hw": {"manufacturer": "Dell", "model": "Latitude 5430"},
            "timestamp": "2026-12-18T08:00:00+01:00",
        })
        _dump("20261218_110000_TK-LAPTOP-SNLEG2.json", {
            "device_id": "TK-LAPTOP-SNLEG2",
            "serial_number": "SNLEG2",
            "status": "COMPLETED",
            "handover_ready": True,
            "duration_seconds": 340,
            "hw": {"manufacturer": "Dell", "model": "Latitude 5430"},
            "timestamp": "2026-12-18T11:00:00+01:00",
        })

        summary = compute_fleet_benchmark_summary(fleet_store=None, reports_dir=rdir)
        # 1 (SID-HIST-1) + 2 (SID-HIST-2A/2B) + 1 (SNLEG1 <= 600s) + 2 (SNLEG2 > 600s) = 6
        self.assertEqual(summary["total_installations"], 6)
        self.assertEqual(summary["successful_installations"], 6)
        self.assertEqual(summary["success_rate_pct"], 100.0)
        # Prosek trajanja: (620 + 500 + 480 + 400 + 360 + 340) / 6 = 450.0
        self.assertEqual(summary["avg_duration_seconds"], 450.0)

        # Proveri da je za SID-HIST-1 sačuvan kanonski TK-* ID i model iz potpunijeg fajla
        run_snh01 = [r for r in summary["recent_runs"] if r["device_id"] == "TK-LAPTOP-SNH01"]
        self.assertEqual(len(run_snh01), 1)
        self.assertEqual(run_snh01[0]["duration_seconds"], 620)
        self.assertEqual(run_snh01[0]["model"], "HP EliteBook 840 G9")

    # =========================================================================
    # 2. IMP-116: Izuzimanje eksternih AGY foldera i DEVICE_INFO.json u benchmark.py
    # =========================================================================

    def test_04_imp116_benchmark_excludes_agy_statuses_and_device_info_subfolders(self):
        """
        Eksterni AGY zapisi (`Servisiran (AGY)`, `U Dijagnostici (AGY)`, `Kvar (AGY)`)
        i podfolderi sa `DEVICE_INFO.json` ne smeju ući u `total_installations`.
        """
        rdir = os.path.join(self.tmp_dir, "bench_agy_116")
        os.makedirs(rdir, exist_ok=True)

        # 2 prava WIS izveštaja
        for idx in (1, 2):
            with open(os.path.join(rdir, f"20261221_100{idx}00_TK-LAPTOP-WIS0{idx}.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "device_id": f"TK-LAPTOP-WIS0{idx}",
                    "computer_name": f"TK-LAPTOP-WIS0{idx}",
                    "serial_number": f"SNWIS0{idx}",
                    "install_session_id": f"SID-WIS-0{idx}",
                    "status": "COMPLETED",
                    "handover_ready": True,
                    "duration_seconds": 500,
                    "timestamp": f"2026-12-21T10:0{idx}:00+01:00",
                }, f)

        # Eksterni AGY podfolderi sa DEVICE_INFO.json + sessions/*.json
        for tag, lbl, st in (
            ("AGY_SER_01", "Servisiran (AGY)", "COMPLETED"),
            ("AGY_DIAG_02", "U Dijagnostici (AGY)", "U_DIJAGNOSTICI"),
            ("AGY_KVAR_03", "Kvar (AGY)", "CRITICAL_ISSUE"),
        ):
            sub = os.path.join(rdir, tag)
            sess_dir = os.path.join(sub, "sessions")
            os.makedirs(sess_dir, exist_ok=True)
            with open(os.path.join(sub, "DEVICE_INFO.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "device_tag": tag,
                    "computer_name": tag,
                    "serial_number": f"SN-{tag}",
                    "status": st,
                    "status_label": lbl,
                    "timestamp": "2026-12-21T11:00:00+01:00",
                }, f)
            with open(os.path.join(sess_dir, "20261221_110000.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "device_tag": tag,
                    "status": st,
                    "summary": "AGY servis",
                    "timestamp": "2026-12-21T11:00:00+01:00",
                }, f)

        # Top-level DEVICE_INFO.json i top-level AGY JSON fajl (zaštita od zaostalih fajlova)
        with open(os.path.join(rdir, "DEVICE_INFO.json"), "w", encoding="utf-8") as f:
            json.dump({"device_tag": "STRAY-AGY", "status": "COMPLETED"}, f)
        with open(os.path.join(rdir, "20261221_120000_AGY_TOP.json"), "w", encoding="utf-8") as f:
            json.dump({
                "device_id": "AGY_TOP",
                "status_label": "Servisiran (AGY)",
                "status": "COMPLETED",
                "duration_seconds": 300,
            }, f)

        # Učitaj sve u FleetStore (što učitava i AGY podfoldere u fleet_devices!) + dodaj žive AGY zapise
        store = FleetStore(reports_dir=rdir)
        store.fleet_devices["LIVE-AGY-DIAG"] = {
            "computer_name": "LIVE-AGY-DIAG",
            "status_label": "U Dijagnostici (AGY)",
            "status": "U Dijagnostici (AGY)",
            "agy_status": "U_DIJAGNOSTICI",
            "last_seen": time.time(),
        }
        store.fleet_devices["LIVE-AGY-KVAR"] = {
            "computer_name": "LIVE-AGY-KVAR",
            "status_label": "Kvar (AGY)",
            "status": "Kvar (AGY)",
            "agy_status": "KVAR_POTVRDJEN",
            "latest_report": {"status": "FAILED", "summary": "Pokvaren SSD"},
            "last_seen": time.time(),
        }

        summary = compute_fleet_benchmark_summary(fleet_store=store, reports_dir=rdir)
        self.assertEqual(summary["total_installations"], 2)
        run_ids = {r["device_id"] for r in summary["recent_runs"]}
        self.assertEqual(run_ids, {"TK-LAPTOP-WIS01", "TK-LAPTOP-WIS02"})

    # =========================================================================
    # 3. IMP-130: BrokenPipeError / ConnectionResetError / TimeoutError zaštita
    # =========================================================================

    def test_05_imp130_send_json_and_stream_file_handle_disconnect_errors_cleanly(self):
        """
        `_send_json`, `_stream_file` i `_stream_packages_tar` moraju tiho vratiti bez izuzetka
        kada klijent prekine vezu u bilo kojoj fazi (send_response, send_header, end_headers, write, flush).
        """
        sample_file = os.path.join(self.tmp_dir, "sample_stream.bin")
        with open(sample_file, "wb") as f:
            f.write(b"WIS-STREAM-DATA" * 2048)

        for exc_cls in (BrokenPipeError, ConnectionResetError, TimeoutError):
            for stage in ("send_response", "send_header", "end_headers"):
                h = _FailingWriteHandler(stage, exc_cls)
                h._send_json({"status": "ok"})
                h._stream_file(sample_file, "sample_stream.bin")
                h._stream_packages_tar([], "empty.tar")

            for wf_stage in ("write", "flush"):
                h = _FailingWriteHandler("none", exc_cls)
                h.wfile = _FailingWfile(wf_stage, exc_cls)
                h._send_json({"status": "ok"})

                h2 = _FailingWriteHandler("none", exc_cls)
                h2.wfile = _FailingWfile(wf_stage, exc_cls)
                h2._stream_file(sample_file, "sample_stream.bin")

    # =========================================================================
    # 4. IMP-126: P5 mikro-bundle GET /api/drivers/pool/bundle/<model>?hwids=...
    # =========================================================================

    def test_06_imp126_get_pool_bundle_with_hwids_streams_micro_bundle(self):
        """
        GET /api/drivers/pool/bundle/<model>?hwids=hwid1,hwid2,... prosleđuje missing_hwids
        u build_bundle_tar i strimuje samo tražene drajver pakete umesto celog model bundle-a.
        """
        pool_dir = os.path.join(self.tmp_dir, "pool_126")
        bundles_dir = os.path.join(self.tmp_dir, "bundles_126")
        pool_mgr = DriverPoolManager(
            pool_dir=pool_dir,
            bundles_dir=bundles_dir,
            bundle_cache_min_hits=99,
        )

        hwid_wifi = r"PCI\VEN_8086&DEV_A0F0"
        hwid_lan = r"PCI\VEN_10EC&DEV_8168"
        hwid_gpu = r"PCI\VEN_8086&DEV_9A49"

        tar_wifi = os.path.join(self.tmp_dir, "drv_wifi.tar")
        tar_lan = os.path.join(self.tmp_dir, "drv_lan.tar")
        tar_gpu = os.path.join(self.tmp_dir, "drv_gpu.tar")
        _create_dummy_driver_tar(tar_wifi, "wifi_pkg", "netwtw10.inf", hwid_wifi, payload_size=4096)
        _create_dummy_driver_tar(tar_lan, "lan_pkg", "rt640x64.inf", hwid_lan, payload_size=4096)
        _create_dummy_driver_tar(tar_gpu, "gpu_pkg", "igdlh64.inf", hwid_gpu, payload_size=65536)

        model = "HP_EliteBook_840_G8"
        for tpath in (tar_wifi, tar_lan, tar_gpu):
            res = pool_mgr.ingest_archive(tpath, model=model, source="harvest")
            self.assertGreaterEqual(res["packages_added"], 1)

        cfg = HubConfig(
            base_dir=self.tmp_dir,
            storage_dir=os.path.join(self.tmp_dir, "st_126"),
            logs_dir=os.path.join(self.tmp_dir, "lg_126"),
            allow_unauthenticated_lan=True,
        )
        port, _ = self._start_server(cfg, pool_mgr=pool_mgr)

        # 1. Puni GET bundle bez ?hwids= sadrži sva 3 paketa
        st_full, hdr_full, raw_full = self._http_request(port, "GET", f"/api/drivers/pool/bundle/{model}")
        self.assertEqual(st_full, 200)
        self.assertEqual(hdr_full.get("X-Driver-Pool-Count"), "3")
        with tarfile.open(fileobj=io.BytesIO(raw_full), mode="r:*") as tf:
            full_names = tf.getnames()
        self.assertTrue(any("netwtw10.inf" in n for n in full_names))
        self.assertTrue(any("rt640x64.inf" in n for n in full_names))
        self.assertTrue(any("igdlh64.inf" in n for n in full_names))

        # 2. P5 mikro-bundle sa 1 URL-enkodiranim HWID-om (samo Wi-Fi, bez 64 KB GPU paketa!)
        q1 = urllib.parse.quote(hwid_wifi, safe="")
        st_one, hdr_one, raw_one = self._http_request(port, "GET", f"/api/drivers/pool/bundle/{model}?hwids={q1}")
        self.assertEqual(st_one, 200)
        self.assertEqual(hdr_one.get("X-Driver-Pool-Count"), "1")
        self.assertEqual(hdr_one.get("X-Driver-Pool-Filtered"), "true")
        self.assertLess(len(raw_one), len(raw_full))
        with tarfile.open(fileobj=io.BytesIO(raw_one), mode="r:*") as tf:
            one_names = tf.getnames()
        self.assertTrue(any("netwtw10.inf" in n for n in one_names))
        self.assertFalse(any("igdlh64.inf" in n for n in one_names))
        self.assertFalse(any("rt640x64.inf" in n for n in one_names))

        # 3. P5 mikro-bundle sa 2 HWID-a razdvojena zarezom (Wi-Fi + LAN, bez GPU)
        q2 = f"{urllib.parse.quote(hwid_wifi, safe='')},{urllib.parse.quote(hwid_lan, safe='')}"
        st_two, hdr_two, raw_two = self._http_request(port, "GET", f"/api/drivers/pool/bundle/{model}?hwids={q2}")
        self.assertEqual(st_two, 200)
        self.assertEqual(hdr_two.get("X-Driver-Pool-Count"), "2")
        with tarfile.open(fileobj=io.BytesIO(raw_two), mode="r:*") as tf:
            two_names = tf.getnames()
        self.assertTrue(any("netwtw10.inf" in n for n in two_names))
        self.assertTrue(any("rt640x64.inf" in n for n in two_names))
        self.assertFalse(any("igdlh64.inf" in n for n in two_names))

        # 4. Nepostojeći HWID -> 404 JSON
        q_miss = urllib.parse.quote(r"PCI\VEN_FFFF&DEV_0000", safe="")
        st_miss, _, data_miss = self._http_json(port, "GET", f"/api/drivers/pool/bundle/{model}?hwids={q_miss}")
        self.assertEqual(st_miss, 404)
        self.assertIn("unmatched_hwids", data_miss)

    # =========================================================================
    # 5. IMP-123: Ignorisanje loopback IP adresa (127.0.0.1, ::1, 0.0.0.0)
    # =========================================================================

    def test_07_imp123_loopback_ips_ignored_and_valid_lan_ip_preserved(self):
        """
        Loopback IP adrese (`127.0.0.1`, `::1`, `0.0.0.0`) nikad ne smeju pregaziti validnu
        LAN/Wi-Fi IP adresu niti se upisati kao IP uređaja na Dashboardu.
        """
        self.assertTrue(is_ignored_loopback_ip("127.0.0.1"))
        self.assertTrue(is_ignored_loopback_ip("127.0.1.1"))
        self.assertTrue(is_ignored_loopback_ip("::1"))
        self.assertTrue(is_ignored_loopback_ip("0.0.0.0"))
        self.assertTrue(is_ignored_loopback_ip("localhost"))
        self.assertFalse(is_ignored_loopback_ip("192.168.88.45"))
        self.assertFalse(is_ignored_loopback_ip("192.168.180.77"))

        store = FleetStore()

        # 1. Prvi heartbeat sa validnim LAN IP-om
        dev_id = store.record_heartbeat({
            "computer_name": "TK-LAPTOP-IP123",
            "serial_number": "SNIP123",
            "ip": "192.168.88.45",
            "network": {"ip": "192.168.88.45", "wifi_ssid": "ServisLAN"},
            "phase": 2,
        }, client_ip="192.168.88.45")

        rec = store.fleet_devices[dev_id]
        self.assertEqual(rec["ip"], "192.168.88.45")
        self.assertEqual(rec["network"]["ip"], "192.168.88.45")
        self.assertEqual(rec["client_ip"], "192.168.88.45")

        # 2. Naknadni heartbeat-ovi sa 127.0.0.1, ::1, 0.0.0.0 ne smeju pregaziti validan IP!
        for bad_ip in ("127.0.0.1", "::1", "0.0.0.0"):
            store.record_heartbeat({
                "computer_name": "TK-LAPTOP-IP123",
                "serial_number": "SNIP123",
                "ip": bad_ip,
                "network": {"ip": bad_ip, "wifi_ssid": "ServisLAN", "nas_status": "OK"},
                "phase": 3,
            }, client_ip=bad_ip)
            rec = store.fleet_devices[dev_id]
            self.assertEqual(rec["ip"], "192.168.88.45")
            self.assertEqual(rec["network"]["ip"], "192.168.88.45")
            self.assertEqual(rec["client_ip"], "192.168.88.45")

        # 3. Session state i lifecycle sa 127.0.0.1 takođe čuvaju 192.168.88.45
        store.record_session_state("TK-LAPTOP-IP123", {
            "computer_name": "TK-LAPTOP-IP123",
            "serial_number": "SNIP123",
            "ip": "127.0.0.1",
            "network": {"ip": "0.0.0.0"},
            "phase": 4,
        }, client_ip="127.0.0.1")
        self.assertEqual(store.fleet_devices[dev_id]["ip"], "192.168.88.45")
        self.assertEqual(store.fleet_devices[dev_id]["network"]["ip"], "192.168.88.45")
        self.assertEqual(store.fleet_devices[dev_id]["client_ip"], "192.168.88.45")

        # 4. Novi validan Wi-Fi IP normalno ažurira polje
        store.record_heartbeat({
            "computer_name": "TK-LAPTOP-IP123",
            "serial_number": "SNIP123",
            "ip": "192.168.180.77",
            "network": {"ip": "192.168.180.77", "wifi_ssid": "ServisWiFi"},
            "phase": 5,
        }, client_ip="192.168.180.77")
        self.assertEqual(store.fleet_devices[dev_id]["ip"], "192.168.180.77")
        self.assertEqual(store.fleet_devices[dev_id]["network"]["ip"], "192.168.180.77")
        self.assertEqual(store.fleet_devices[dev_id]["client_ip"], "192.168.180.77")

        # 5. HTTP uređaj koji šalje samo 127.0.0.1 (bez validnog LAN IP-a) na Dashboardu nikad nema loopback IP
        cfg = HubConfig(
            base_dir=self.tmp_dir,
            storage_dir=os.path.join(self.tmp_dir, "st_123"),
            logs_dir=os.path.join(self.tmp_dir, "lg_123"),
            allow_unauthenticated_lan=True,
        )
        port, http_store = self._start_server(cfg)
        st_hb, _, _ = self._http_json(port, "POST", "/api/heartbeat", {
            "computer_name": "TK-LAPTOP-LOOPONLY",
            "serial_number": "SNLOOPONLY",
            "ip": "127.0.0.1",
            "network": {"ip": "::1", "wifi_ssid": "Local"},
            "phase": 2,
        })
        self.assertEqual(st_hb, 200)

        summary = http_store.get_devices_summary()
        loop_rec = summary["TK-LAPTOP-LOOPONLY"]
        self.assertNotIn(loop_rec.get("ip"), ("127.0.0.1", "::1", "0.0.0.0"))
        self.assertNotIn((loop_rec.get("network") or {}).get("ip"), ("127.0.0.1", "::1", "0.0.0.0"))
        self.assertNotIn(loop_rec.get("client_ip"), ("127.0.0.1", "::1", "0.0.0.0"))

        # Proveri i unit merge_session_report_payloads zaštitu od loopback IP-a
        merged_rep = merge_session_report_payloads(
            {"install_session_id": "S-IP", "ip": "192.168.88.10", "network": {"ip": "192.168.88.10"}},
            {"install_session_id": "S-IP", "ip": "127.0.0.1", "network": {"ip": "0.0.0.0"}},
        )
        self.assertEqual(merged_rep["ip"], "192.168.88.10")
        self.assertEqual(merged_rep["network"]["ip"], "192.168.88.10")


if __name__ == "__main__":
    unittest.main()
