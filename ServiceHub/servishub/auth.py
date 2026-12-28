"""
servishub.auth
==============
Upravljanje korisnicima, PBKDF2-SHA256 lozinkama, potpisanim v2 sesijama i
granularnim pravima pristupa (RBAC) za WIS ServisHub. Zero-dependency (stdlib).
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

PBKDF2_ITERATIONS = 260000
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")

# Redosled i opisi prava pristupa po delovima sistema
ALL_PERMISSIONS: Tuple[Tuple[str, str, str], ...] = (
    ("fleet", "Flota & Pregled", "Flota, QR pregled, specifikacije, monitor ekrana i live logovi"),
    ("records", "Kartoni & Istorija", "Arhiva servisnih kartona, štampa/PDF i istorija uređaja"),
    ("commands", "Komande & AGY", "Daljinske komande na mašinama, masovne akcije i servisne beleške"),
    ("drivers", "Drajveri & Model DNA", "Driver Pool, OEM katalozi, profili modela i prediktivni keš"),
    ("updates", "Windows 11 Zakrpe", "Keširanje, otpremanje i brisanje Windows zakrpa"),
    ("wis", "WIS Mediji & USB", "Master ISO, potpisani Payload i UEFI USB Builder"),
    ("analytics", "Analitika & Sistem", "Benchmark analitika i Live Server Vitals"),
    ("users", "Korisnici & Prava", "Dodavanje, izmena, deaktivacija i brisanje korisnika"),
)

VALID_PERMISSION_KEYS = frozenset(k for k, _, _ in ALL_PERMISSIONS)
ALL_PERMISSION_LIST = [k for k, _, _ in ALL_PERMISSIONS]


def get_available_permissions_payload() -> List[Dict[str, str]]:
    return [
        {"key": k, "label": label, "desc": desc}
        for k, label, desc in ALL_PERMISSIONS
    ]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_username(username: str) -> str:
    return str(username or "").strip().lower()


def validate_username(username: str) -> str:
    norm = _normalize_username(username)
    if not USERNAME_RE.fullmatch(norm):
        raise ValueError(
            "Korisničko ime mora imati 2–32 znaka (mala slova, brojevi, tačka, crtica ili donja crta)."
        )
    return norm


def normalize_permissions(perms: Optional[Sequence[str]], is_superadmin: bool = False) -> List[str]:
    if is_superadmin:
        return list(ALL_PERMISSION_LIST)
    if not perms:
        return []
    seen = set()
    out: List[str] = []
    for p in perms:
        key = str(p or "").strip().lower()
        if key in VALID_PERMISSION_KEYS and key not in seen:
            seen.add(key)
            out.append(key)
    # Zadrži kanonski redosled
    order_idx = {k: i for i, k in enumerate(ALL_PERMISSION_LIST)}
    out.sort(key=lambda k: order_idx.get(k, 999))
    return out


def hash_password(password: str, salt_hex: Optional[str] = None) -> Tuple[str, str]:
    pw = str(password or "")
    if not salt_hex:
        salt_bytes = secrets.token_bytes(16)
        salt_hex = salt_bytes.hex()
    else:
        salt_bytes = bytes.fromhex(salt_hex)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        pw.encode("utf-8"),
        salt_bytes,
        PBKDF2_ITERATIONS,
    )
    return salt_hex, digest.hex()


def verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    if not password or not salt_hex or not hash_hex:
        return False
    try:
        _, computed_hex = hash_password(password, salt_hex=salt_hex)
    except Exception:
        return False
    return hmac.compare_digest(computed_hex, str(hash_hex))


def _v2_session_key(secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), b"wishub-user-session-v2", hashlib.sha256).digest()


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(val: str) -> bytes:
    pad = "=" * ((4 - len(val) % 4) % 4)
    return base64.urlsafe_b64decode((val + pad).encode("ascii"))


def sign_user_session(secret: str, username: str, token_version: int, exp_ts: int) -> str:
    payload = {
        "u": _normalize_username(username),
        "v": int(token_version),
        "exp": int(exp_ts),
    }
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = _b64u_encode(raw_json)
    sig = hmac.new(_v2_session_key(secret), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"v2.{b64}.{sig}"


def verify_user_session(cookie_val: str, secret: str) -> Optional[Dict[str, Any]]:
    if not cookie_val or not secret or not cookie_val.startswith("v2."):
        return None
    parts = cookie_val.split(".")
    if len(parts) != 3:
        return None
    _, b64, sig = parts
    if not b64 or not sig:
        return None
    expected_sig = hmac.new(_v2_session_key(secret), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        payload = json.loads(_b64u_decode(b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        exp_ts = int(payload.get("exp") or 0)
        if exp_ts <= int(time.time()):
            return None
        username = _normalize_username(payload.get("u") or "")
        version = int(payload.get("v") or 0)
        if not username:
            return None
        return {"u": username, "v": version, "exp": exp_ts}
    except Exception:
        return None


def user_has_permission(user_dict: Optional[Dict[str, Any]], perm: str) -> bool:
    if not user_dict or not isinstance(user_dict, dict):
        return False
    if user_dict.get("is_superadmin") is True:
        return True
    p = str(perm or "").strip().lower()
    return p in (user_dict.get("permissions") or [])


def _sanitize_user(rec: Dict[str, Any]) -> Dict[str, Any]:
    is_sa = bool(rec.get("is_superadmin"))
    return {
        "username": str(rec.get("username") or ""),
        "display_name": str(rec.get("display_name") or rec.get("username") or ""),
        "permissions": list(ALL_PERMISSION_LIST) if is_sa else normalize_permissions(rec.get("permissions")),
        "is_superadmin": is_sa,
        "disabled": bool(rec.get("disabled")),
        "token_version": int(rec.get("token_version") or 1),
        "created_at": rec.get("created_at") or "",
        "updated_at": rec.get("updated_at") or "",
        "last_login": rec.get("last_login") or "",
    }


class UserStore:
    """Thread-safe JSON skladište korisnika sa PBKDF2 lozinkama i atomskim upisom (0600)."""

    def __init__(self, file_path: str):
        self.file_path = os.path.abspath(file_path)
        self._lock = threading.RLock()
        self._last_mtime_ns: Optional[int] = None
        self._data: Dict[str, Any] = {"session_secret": "", "users": {}}
        self._load_locked(force=True)

    def _load_locked(self, force: bool = False) -> None:
        if not os.path.isfile(self.file_path):
            if force:
                self._data = {"session_secret": secrets.token_hex(32), "users": {}}
                self._last_mtime_ns = None
            return
        try:
            st = os.stat(self.file_path)
            if not force and self._last_mtime_ns == st.st_mtime_ns:
                return
            with open(self.file_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                return
            users = raw.get("users")
            if not isinstance(users, dict):
                users = {}
            secret = str(raw.get("session_secret") or "").strip()
            if not secret:
                secret = secrets.token_hex(32)
            self._data = {"session_secret": secret, "users": users}
            self._last_mtime_ns = st.st_mtime_ns
        except Exception:
            if force:
                self._data = {"session_secret": secrets.token_hex(32), "users": {}}

    def _save_locked(self) -> None:
        parent = os.path.dirname(self.file_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if not self._data.get("session_secret"):
            self._data["session_secret"] = secrets.token_hex(32)
        tmp_path = f"{self.file_path}.{secrets.token_hex(4)}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.file_path)
        try:
            os.chmod(self.file_path, 0o600)
            self._last_mtime_ns = os.stat(self.file_path).st_mtime_ns
        except OSError:
            pass

    def get_signing_secret(self, fallback_admin_token: str = "") -> str:
        tok = str(fallback_admin_token or "").strip()
        if tok:
            return tok
        with self._lock:
            self._load_locked()
            secret = str(self._data.get("session_secret") or "").strip()
            if not secret:
                secret = secrets.token_hex(32)
                self._data["session_secret"] = secret
                self._save_locked()
            return secret

    def has_active_users(self) -> bool:
        with self._lock:
            self._load_locked()
            for rec in self._data.get("users", {}).values():
                if isinstance(rec, dict) and not rec.get("disabled"):
                    return True
            return False

    def list_users(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._load_locked()
            users = self._data.get("users", {})
            out = [_sanitize_user(rec) for rec in users.values() if isinstance(rec, dict)]
            out.sort(key=lambda u: (0 if u["is_superadmin"] else 1, u["username"]))
            return out

    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        key = _normalize_username(username)
        if not key:
            return None
        with self._lock:
            self._load_locked()
            rec = self._data.get("users", {}).get(key)
            if not isinstance(rec, dict):
                return None
            return _sanitize_user(rec)

    def authenticate(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        key = _normalize_username(username)
        if not key or not password:
            return None
        with self._lock:
            self._load_locked()
            rec = self._data.get("users", {}).get(key)
            if not isinstance(rec, dict) or rec.get("disabled"):
                return None
            if not verify_password(password, rec.get("password_salt", ""), rec.get("password_hash", "")):
                return None
            rec["last_login"] = _utc_now_iso()
            self._save_locked()
            return _sanitize_user(rec)

    def resolve_session(self, cookie_val: str, secret: str) -> Optional[Dict[str, Any]]:
        claims = verify_user_session(cookie_val, secret)
        if not claims:
            return None
        with self._lock:
            self._load_locked()
            rec = self._data.get("users", {}).get(claims["u"])
            if not isinstance(rec, dict) or rec.get("disabled"):
                return None
            if int(rec.get("token_version") or 1) != int(claims["v"]):
                return None
            return _sanitize_user(rec)

    def create_user(
        self,
        username: str,
        password: str,
        permissions: Optional[Sequence[str]] = None,
        display_name: str = "",
        is_superadmin: bool = False,
    ) -> Dict[str, Any]:
        uname = validate_username(username)
        pw = str(password or "")
        if len(pw) < 6:
            raise ValueError("Lozinka mora imati najmanje 6 karaktera.")
        with self._lock:
            self._load_locked()
            users = self._data.setdefault("users", {})
            if uname in users:
                raise FileExistsError(f"Korisnik '{uname}' već postoji.")
            salt_hex, hash_hex = hash_password(pw)
            now_iso = _utc_now_iso()
            rec = {
                "username": uname,
                "display_name": str(display_name or uname).strip()[:64] or uname,
                "password_salt": salt_hex,
                "password_hash": hash_hex,
                "permissions": normalize_permissions(permissions, is_superadmin=is_superadmin),
                "is_superadmin": bool(is_superadmin),
                "disabled": False,
                "token_version": 1,
                "created_at": now_iso,
                "updated_at": now_iso,
                "last_login": "",
            }
            users[uname] = rec
            self._save_locked()
            return _sanitize_user(rec)

    def update_user(
        self,
        username: str,
        display_name: Optional[str] = None,
        permissions: Optional[Sequence[str]] = None,
        password: Optional[str] = None,
        disabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        key = _normalize_username(username)
        with self._lock:
            self._load_locked()
            users = self._data.get("users", {})
            rec = users.get(key)
            if not isinstance(rec, dict):
                raise KeyError(f"Korisnik '{key}' nije pronađen.")
            is_sa = bool(rec.get("is_superadmin"))
            bump_token = False

            if display_name is not None:
                rec["display_name"] = str(display_name).strip()[:64] or rec["username"]

            if permissions is not None:
                rec["permissions"] = normalize_permissions(permissions, is_superadmin=is_sa)

            if password is not None and str(password) != "":
                pw = str(password)
                if len(pw) < 6:
                    raise ValueError("Lozinka mora imati najmanje 6 karaktera.")
                salt_hex, hash_hex = hash_password(pw)
                rec["password_salt"] = salt_hex
                rec["password_hash"] = hash_hex
                bump_token = True

            if disabled is not None:
                if is_sa and bool(disabled):
                    raise ValueError("Glavni admin nalog ne može biti deaktiviran.")
                if bool(disabled) != bool(rec.get("disabled")):
                    rec["disabled"] = bool(disabled)
                    if rec["disabled"]:
                        bump_token = True

            if bump_token:
                rec["token_version"] = int(rec.get("token_version") or 1) + 1
            rec["updated_at"] = _utc_now_iso()
            self._save_locked()
            return _sanitize_user(rec)

    def delete_user(self, username: str) -> bool:
        key = _normalize_username(username)
        with self._lock:
            self._load_locked()
            users = self._data.get("users", {})
            rec = users.get(key)
            if not isinstance(rec, dict):
                return False
            if rec.get("is_superadmin"):
                raise ValueError("Glavni admin nalog ne može biti obrisan.")
            del users[key]
            self._save_locked()
            return True

    def ensure_initial_admin(
        self,
        username: str,
        password: str,
        display_name: str = "Glavni Administrator",
        force_password: bool = False,
    ) -> Dict[str, Any]:
        uname = validate_username(username)
        with self._lock:
            self._load_locked()
            users = self._data.get("users", {})
            if uname in users:
                rec = users[uname]
                changed = False
                if not rec.get("is_superadmin"):
                    rec["is_superadmin"] = True
                    rec["permissions"] = list(ALL_PERMISSION_LIST)
                    changed = True
                if rec.get("disabled"):
                    rec["disabled"] = False
                    changed = True
                if force_password and password:
                    salt_hex, hash_hex = hash_password(password)
                    rec["password_salt"] = salt_hex
                    rec["password_hash"] = hash_hex
                    rec["token_version"] = int(rec.get("token_version") or 1) + 1
                    changed = True
                if changed:
                    rec["updated_at"] = _utc_now_iso()
                    self._save_locked()
                return _sanitize_user(rec)
            return self.create_user(
                username=uname,
                password=password,
                permissions=ALL_PERMISSION_LIST,
                display_name=display_name,
                is_superadmin=True,
            )
