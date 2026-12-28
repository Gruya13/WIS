"""
tests.test_users_rbac
=====================
Testovi za korisnički sistem, PBKDF2-SHA256 lozinke, v2 potpisane sesije,
granularna prava pristupa (RBAC) i /api/users REST API.
"""

import json
import os
import shutil
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

from servishub.auth import ALL_PERMISSION_LIST, UserStore
from servishub.config import HubConfig
from servishub.handlers import ServisHubHandler, _PUBLIC_LOGIN_FAILS, _PUBLIC_LOGIN_LOCK
from servishub.telemetry import FleetStore


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestUsersRBAC(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="wis_rbac_")
        with _PUBLIC_LOGIN_LOCK:
            _PUBLIC_LOGIN_FAILS.clear()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        with _PUBLIC_LOGIN_LOCK:
            _PUBLIC_LOGIN_FAILS.clear()

    def _start_server(self, public_url="https://wis.ig-systems.rs", admin_token="master-tok-99"):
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
        ustore = UserStore(os.path.join(cfg.storage_dir, "users.json"))
        ustore.ensure_initial_admin("admin", "TestAdmin123!@#", display_name="Glavni Admin")

        store = FleetStore(reports_dir=cfg.reports_dir, live_logs_dir=cfg.live_logs_dir)
        store.record_heartbeat({"computer_name": "TK-PF4C87T7", "phase": 3, "worker_progress": 50}, "192.168.170.55")

        class _TestHandler(ServisHubHandler):
            def log_message(self, format, *args):
                pass

        _TestHandler.config = cfg
        _TestHandler.fleet_store = store
        _TestHandler.user_store = ustore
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
        return f"http://127.0.0.1:{port}", cfg, ustore

    def _request(self, url, method="GET", headers=None, data=None):
        opener = urllib.request.build_opener(_NoRedirectHandler())
        req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read().decode("utf-8", errors="replace")

    def _login_form(self, base, username, password, cf_hdr=None):
        hdrs = {"Content-Type": "application/x-www-form-urlencoded", **(cf_hdr or {})}
        form = urllib.parse.urlencode({"username": username, "password": password, "next": "/"}).encode("utf-8")
        return self._request(f"{base}/auth/login", method="POST", headers=hdrs, data=form)

    def _login_json(self, base, username, password, cf_hdr=None):
        hdrs = {"Content-Type": "application/json", "Accept": "application/json", **(cf_hdr or {})}
        body = json.dumps({"username": username, "password": password}).encode("utf-8")
        return self._request(f"{base}/auth/login", method="POST", headers=hdrs, data=body)

    def test_01_user_store_hash_permissions_and_superadmin_protection(self):
        fp = os.path.join(self.tmp_dir, "users.json")
        store = UserStore(fp)
        admin = store.ensure_initial_admin("admin", "SecretPass123!")
        self.assertEqual(admin["username"], "admin")
        self.assertTrue(admin["is_superadmin"])
        self.assertEqual(set(admin["permissions"]), set(ALL_PERMISSION_LIST))
        self.assertNotIn("password_hash", admin)
        self.assertNotIn("password_salt", admin)

        # Fajl ima chmod 0600 i ne sadrži plain-text lozinku
        mode = stat.S_IMODE(os.stat(fp).st_mode)
        self.assertEqual(mode, 0o600)
        with open(fp, "r", encoding="utf-8") as fh:
            raw_txt = fh.read()
        self.assertNotIn("SecretPass123!", raw_txt)
        self.assertIn('"password_hash"', raw_txt)
        self.assertIn('"password_salt"', raw_txt)

        # Superadmin ne može biti deaktiviran niti obrisan
        with self.assertRaises(ValueError):
            store.update_user("admin", disabled=True)
        with self.assertRaises(ValueError):
            store.delete_user("admin")

        # Autentikacija
        self.assertIsNone(store.authenticate("admin", "wrong"))
        self.assertIsNotNone(store.authenticate("ADMIN", "SecretPass123!"))

    def test_02_http_login_v2_cookie_and_rbac_enforcement(self):
        base, _, _ = self._start_server()
        cf_hdr = {"CF-Connecting-IP": "1.2.3.4", "Host": "wis.ig-systems.rs"}

        # Login stranica nudi korisničko ime i lozinku
        st_lg, _, body_lg = self._request(f"{base}/auth/login", headers=cf_hdr)
        self.assertEqual(st_lg, 200)
        self.assertIn('name="username"', body_lg)
        self.assertIn('name="password"', body_lg)

        # Pogrešna lozinka -> 401
        st_bad, _, _ = self._login_form(base, "admin", "pogresna", cf_hdr=cf_hdr)
        self.assertEqual(st_bad, 401)

        # Ispravan admin login -> 303 + v2 cookie
        st_ok, hdrs_ok, _ = self._login_form(base, "admin", "TestAdmin123!@#", cf_hdr=cf_hdr)
        self.assertEqual(st_ok, 303)
        set_cookie = hdrs_ok.get("Set-Cookie", "")
        self.assertIn("wishub_session=v2.", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Secure", set_cookie)
        admin_cookie = set_cookie.split(";", 1)[0]
        admin_hdr = {**cf_hdr, "Cookie": admin_cookie}

        # /api/auth/me za admina
        st_me, _, body_me = self._request(f"{base}/api/auth/me", headers=admin_hdr)
        self.assertEqual(st_me, 200)
        me_data = json.loads(body_me)
        self.assertTrue(me_data["authenticated"])
        self.assertEqual(me_data["user"]["username"], "admin")
        self.assertTrue(me_data["user"]["is_superadmin"])

        # Admin kreira ograničenog korisnika "pult" (samo fleet + records)
        st_cr, _, body_cr = self._request(
            f"{base}/api/users",
            method="POST",
            headers={**admin_hdr, "Content-Type": "application/json"},
            data=json.dumps({
                "username": "pult",
                "display_name": "Prodajni Pult",
                "password": "PultPass123!",
                "permissions": ["fleet", "records"],
            }).encode("utf-8"),
        )
        self.assertEqual(st_cr, 201)
        self.assertEqual(json.loads(body_cr)["user"]["username"], "pult")

        # Prijava kao "pult" preko JSON-a
        st_p, hdrs_p, body_p = self._login_json(base, "pult", "PultPass123!", cf_hdr=cf_hdr)
        self.assertEqual(st_p, 200)
        pult_data = json.loads(body_p)
        self.assertEqual(pult_data["user"]["permissions"], ["fleet", "records"])
        pult_cookie = hdrs_p.get("Set-Cookie", "").split(";", 1)[0]
        pult_hdr = {**cf_hdr, "Cookie": pult_cookie}

        # Dozvoljene rute za "pult"
        st_dev, _, _ = self._request(f"{base}/api/devices", headers=pult_hdr)
        self.assertEqual(st_dev, 200)
        st_rep, _, _ = self._request(f"{base}/api/reports", headers=pult_hdr)
        self.assertEqual(st_rep, 200)
        st_pme, _, body_pme = self._request(f"{base}/api/auth/me", headers=pult_hdr)
        self.assertEqual(st_pme, 200)
        self.assertEqual(json.loads(body_pme)["user"]["username"], "pult")

        # Zabranjene rute za "pult" -> 403
        st_cmd, _, _ = self._request(
            f"{base}/api/devices/TK-PF4C87T7/command",
            method="POST",
            headers={**pult_hdr, "Content-Type": "application/json"},
            data=json.dumps({"action": "retry_phase"}).encode("utf-8"),
        )
        self.assertEqual(st_cmd, 403)
        for ep in ("/api/users", "/api/updates/status", "/api/benchmark/summary"):
            st_forb, _, _ = self._request(f"{base}{ep}", headers=pult_hdr)
            self.assertEqual(st_forb, 403, f"Očekivan 403 na {ep} za korisnika bez prava")

        # Admin dodaje pravo 'commands' korisniku "pult" -> odmah važi bez novog logina
        st_up, _, _ = self._request(
            f"{base}/api/users/pult/update",
            method="POST",
            headers={**admin_hdr, "Content-Type": "application/json"},
            data=json.dumps({"permissions": ["fleet", "records", "commands"]}).encode("utf-8"),
        )
        self.assertEqual(st_up, 200)
        st_cmd2, _, _ = self._request(
            f"{base}/api/devices/TK-PF4C87T7/command",
            method="POST",
            headers={**pult_hdr, "Content-Type": "application/json"},
            data=json.dumps({"action": "retry_phase"}).encode("utf-8"),
        )
        self.assertEqual(st_cmd2, 200)

        # Deaktivacija odmah poništava staru sesiju ("pult" -> 401)
        st_dis, _, _ = self._request(
            f"{base}/api/users/pult/update",
            method="POST",
            headers={**admin_hdr, "Content-Type": "application/json"},
            data=json.dumps({"disabled": True}).encode("utf-8"),
        )
        self.assertEqual(st_dis, 200)
        st_after_dis, _, _ = self._request(f"{base}/api/devices", headers=pult_hdr)
        self.assertEqual(st_after_dis, 401)

        # Reaktivacija + promena lozinke takođe poništava staru sesiju
        self._request(
            f"{base}/api/users/pult/update",
            method="POST",
            headers={**admin_hdr, "Content-Type": "application/json"},
            data=json.dumps({"disabled": False, "password": "NewPultPass456!"}).encode("utf-8"),
        )
        st_old_pw_cookie, _, _ = self._request(f"{base}/api/devices", headers=pult_hdr)
        self.assertEqual(st_old_pw_cookie, 401)

        # Nova lozinka radi
        st_new_lg, _, _ = self._login_json(base, "pult", "NewPultPass456!", cf_hdr=cf_hdr)
        self.assertEqual(st_new_lg, 200)

        # Admin ne može obrisati samog sebe
        st_self_del, _, _ = self._request(
            f"{base}/api/users/admin/delete",
            method="POST",
            headers={**admin_hdr, "Content-Type": "application/json"},
            data=b"{}",
        )
        self.assertEqual(st_self_del, 400)

        # Admin briše korisnika "pult"
        st_del, _, _ = self._request(
            f"{base}/api/users/pult/delete",
            method="POST",
            headers={**admin_hdr, "Content-Type": "application/json"},
            data=b"{}",
        )
        self.assertEqual(st_del, 200)


if __name__ == "__main__":
    unittest.main()
