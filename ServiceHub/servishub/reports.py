"""
servishub.reports
=================
Generisanje profesionalnih Markdown servisnih kartona i perzistencija JSON izveštaja.
"""

import errno
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from servishub.drivers.cache import sanitize_id

_ENOSPC_LOG_LOCK = threading.Lock()
_LAST_ENOSPC_LOG_TS = 0.0

IMAGE_TYPES = frozenset({"preinstalled", "lean"})

AUTOPILOT_CANONICAL_FIELDS = (
    "matrix_code",
    "status_level",
    "binary_verdict",
    "is_locked",
    "confirmed_free",
    "tenant_domain",
    "tenant_id",
    "assigned_device_name",
    "query_mode",
    "has_local_traces",
    "source",
)

_AUTOPILOT_LOCKED_MATRIX_CODES = frozenset({
    "LOCKED_TENANT",
    "HIDDEN_LOCK",
    "AUTOPILOT_LOCKED",
    "WINPE_PREFORMAT_LOCKED",
    "OOBE_ZTD_LOCKED",
})

_AUTOPILOT_UNVERIFIED_PREFIXES = (
    "UNVERIFIED",
    "OFFLINE",
    "UNKNOWN",
    "ERROR",
    "TIMEOUT",
    "SKIPPED",
    "NOT_CHECKED",
    "NIJE_PROVERENO",
)


def normalize_image_type(value) -> str:
    """Normalizuje tip WIM slike u kanonske vrednosti 'preinstalled' ili 'lean' (podrazumevano 'lean')."""
    if value is None or isinstance(value, bool):
        return "lean"
    norm = str(value).strip().lower()
    if norm in ("preinstalled", "golden", "heavy", "heavy_only", "golden_preinstalled"):
        return "preinstalled"
    return "lean"


def normalize_wim_version(value) -> str:
    """Normalizuje verziju WIM slike (string do 128 znakova ili 'unknown')."""
    if value is None or isinstance(value, bool):
        return "unknown"
    s = str(value).strip()
    if not s or s.lower() in ("none", "null", "n/a", "na", "nepoznato"):
        return "unknown"
    return s[:128]


def extract_image_profile(data: dict) -> tuple[str, str, bool]:
    """
    Izdvaja (image_type, wim_version, has_explicit_image_type) iz payload-a ili izveštaja
    (top-level, run_meta, image_profile, benchmark, latest_report).
    """
    if not isinstance(data, dict):
        return ("lean", "unknown", False)

    sources = [data]
    for nested_key in ("run_meta", "image_profile", "benchmark", "latest_report"):
        nested_obj = data.get(nested_key)
        if isinstance(nested_obj, dict):
            sources.append(nested_obj)
            if nested_key == "latest_report":
                for sub_key in ("run_meta", "image_profile", "benchmark"):
                    sub_obj = nested_obj.get(sub_key)
                    if isinstance(sub_obj, dict):
                        sources.append(sub_obj)

    found_type = None
    found_ver = None
    for src in sources:
        if found_type is None:
            raw_t = src.get("image_type")
            if raw_t is not None and not isinstance(raw_t, bool) and str(raw_t).strip():
                found_type = normalize_image_type(raw_t)
        if found_ver is None:
            raw_v = src.get("wim_version")
            if raw_v is not None and not isinstance(raw_v, bool):
                nv = normalize_wim_version(raw_v)
                if nv != "unknown":
                    found_ver = nv

    return (found_type or "lean", found_ver or "unknown", found_type is not None)


def merge_image_profile(existing_data: dict, incoming_data: dict) -> tuple[str, str]:
    """
    Spaja image_type i wim_version tako da prazan/implicitni 'lean' ili 'unknown'
    ne pregazi već poznati 'preinstalled' profil ili konkretnu verziju WIM-a.
    """
    ex_type, ex_ver, ex_explicit = extract_image_profile(existing_data if isinstance(existing_data, dict) else {})
    in_type, in_ver, in_explicit = extract_image_profile(incoming_data if isinstance(incoming_data, dict) else {})

    if in_explicit:
        # Eksplicitni 'preinstalled' uvek pobeđuje; eksplicitni 'lean' ne gazi 'preinstalled' osim ako ex nije eksplicitan
        if in_type == "preinstalled":
            final_type = "preinstalled"
        elif ex_explicit and ex_type == "preinstalled":
            final_type = "preinstalled"
        else:
            final_type = in_type
    elif ex_explicit:
        final_type = ex_type
    else:
        final_type = "lean"

    final_ver = in_ver if in_ver != "unknown" else ex_ver
    return (final_type, final_ver)


def _ap_clean_str(val, max_len: int = 128) -> str:
    if val is None or isinstance(val, bool):
        return ""
    s = str(val).strip()
    if s.lower() in ("none", "null", "n/a", "na", "nepoznato"):
        return ""
    return s[:max_len]


def has_canonical_autopilot_fields(ap) -> bool:
    """Proverava da li autopilot rečnik sadrži bilo koje v3.5.5 kanonsko polje."""
    if not isinstance(ap, dict) or not ap:
        return False
    return any(k in ap for k in AUTOPILOT_CANONICAL_FIELDS) or ("is_registered" in ap)


def normalize_autopilot_payload(raw_ap, default_source: str = "") -> dict:
    """
    Normalizuje dolazni autopilot objekat u kanonski IMP-114 format:
      matrix_code, status_level (CRITICAL|OK|WARNING),
      binary_verdict (IMA_AUTOPILOT|NEMA_AUTOPILOT|NIJE_PROVERENO),
      is_locked, confirmed_free, tenant_domain, tenant_id,
      assigned_device_name, query_mode, has_local_traces, source.
    Strogo zabranjuje lažno zeleno (OK/NEMA_AUTOPILOT) bez eksplicitnog confirmed_free=True.
    """
    src = raw_ap if isinstance(raw_ap, dict) else {}

    raw_matrix = _ap_clean_str(src.get("matrix_code"), 64).upper()
    raw_verdict = _ap_clean_str(src.get("binary_verdict"), 32).upper().replace(" ", "_")
    raw_status = _ap_clean_str(src.get("status"), 64)
    raw_status_up = raw_status.upper()

    parsed_locked = _parse_optional_bool(src.get("is_locked"))
    parsed_registered = _parse_optional_bool(src.get("is_registered"))
    parsed_confirmed_free = _parse_optional_bool(src.get("confirmed_free"))
    parsed_local_traces = _parse_optional_bool(src.get("has_local_traces"))

    tenant_domain = _ap_clean_str(src.get("tenant_domain") or src.get("tenant"), 256)
    tenant_id = _ap_clean_str(src.get("tenant_id"), 128)
    assigned_device_name = _ap_clean_str(src.get("assigned_device_name"), 128)
    query_mode = _ap_clean_str(src.get("query_mode"), 64) or "unknown"
    source_val = _ap_clean_str(src.get("source"), 64) or _ap_clean_str(default_source, 64) or "unknown"

    is_locked = bool(
        parsed_locked is True
        or parsed_registered is True
        or raw_verdict == "IMA_AUTOPILOT"
        or raw_matrix in _AUTOPILOT_LOCKED_MATRIX_CODES
        or raw_status_up in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT", "LOCKED_TENANT", "HIDDEN_LOCK")
    )

    is_explicit_unverified = bool(
        raw_verdict == "NIJE_PROVERENO"
        or any(raw_matrix.startswith(pref) for pref in _AUTOPILOT_UNVERIFIED_PREFIXES)
        or raw_status_up in ("UNVERIFIED", "OFFLINE", "NIJE_PROVERENO", "NEPOZNATO", "AADMDM")
    )

    if is_locked:
        confirmed_free = False
        binary_verdict = "IMA_AUTOPILOT"
        status_level = "CRITICAL"
        matrix_code = raw_matrix or "LOCKED_TENANT"
    elif (
        not is_explicit_unverified
        and parsed_confirmed_free is True
        and parsed_registered is not True
    ):
        confirmed_free = True
        binary_verdict = "NEMA_AUTOPILOT"
        status_level = "OK"
        matrix_code = raw_matrix or "CONFIRMED_CLEAN"
    else:
        confirmed_free = False
        binary_verdict = "NIJE_PROVERENO"
        status_level = "WARNING"
        if raw_matrix:
            matrix_code = raw_matrix
        elif parsed_local_traces is True:
            matrix_code = "UNVERIFIED_LOCAL_TRACES"
        else:
            matrix_code = "UNVERIFIED_CLEAN"

    has_local_traces = bool(
        parsed_local_traces is True
        or (is_locked and source_val in ("winpe_preformat", "local_forensics"))
    )

    out = {
        "matrix_code": matrix_code,
        "status_level": status_level,
        "binary_verdict": binary_verdict,
        "is_locked": is_locked,
        "confirmed_free": confirmed_free,
        "tenant_domain": tenant_domain,
        "tenant_id": tenant_id,
        "assigned_device_name": assigned_device_name,
        "query_mode": query_mode,
        "has_local_traces": has_local_traces,
        "source": source_val,
    }
    if isinstance(src.get("evidence_sources"), list):
        clean_ev = [_ap_clean_str(x, 64) for x in src["evidence_sources"] if _ap_clean_str(x, 64)]
        if clean_ev:
            out["evidence_sources"] = list(dict.fromkeys(clean_ev))
    return out


def _autopilot_strength(ap: dict) -> int:
    """Rangira snagu Autopilot dokaza: 3=is_locked (nepregazivo), 2=confirmed_free, 1=unverified, 0=prazno."""
    if not isinstance(ap, dict) or not ap:
        return 0
    norm = normalize_autopilot_payload(ap)
    if norm["is_locked"] or norm["binary_verdict"] == "IMA_AUTOPILOT":
        return 3
    if norm["confirmed_free"] and norm["binary_verdict"] == "NEMA_AUTOPILOT":
        return 2
    return 1


def merge_autopilot_status(existing_ap, incoming_ap, default_source: str = "") -> dict:
    """
    IMP-114 zaštita integriteta pri spajanju postojećeg i dolaznog Autopilot zapisa:
    - Jednom potvrđen `is_locked=True` (npr. iz winpe_preformat ili oobe_ztd) NIKADA ne sme
      biti pregažen praznim, UNVERIFIED, NIJE_PROVERENO niti ne-zaključanim kasnijim heartbeat-om.
    - Potvrđeno slobodan (`confirmed_free=True`, NEMA_AUTOPILOT) ne sme biti degradiran
      praznim ili UNVERIFIED heartbeat-om, ali ga jači `is_locked=True` dokaz uvek nadjačava.
    - Čuva kompatibilnost sa nasleđenim minimalnim dict-om (npr. {'status': 'OK'}) ako nema novog zapisa.
    """
    ex = existing_ap if isinstance(existing_ap, dict) and existing_ap else {}
    inc = incoming_ap if isinstance(incoming_ap, dict) and incoming_ap else {}

    if not ex and not inc:
        return {}
    if ex and not inc:
        if has_canonical_autopilot_fields(ex):
            return normalize_autopilot_payload(ex)
        return dict(ex)
    if inc and not ex:
        if has_canonical_autopilot_fields(inc) or _ap_clean_str(inc.get("status"), 64).upper() in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT"):
            return normalize_autopilot_payload(inc, default_source=default_source)
        return dict(inc)

    # Oba postoje: ako nijedan nema kanonska polja i nije zaključan, zadrži jednostavni merge radi BC
    ex_canon = has_canonical_autopilot_fields(ex) or _ap_clean_str(ex.get("status"), 64).upper() in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT")
    inc_canon = has_canonical_autopilot_fields(inc) or _ap_clean_str(inc.get("status"), 64).upper() in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT")
    if not ex_canon and not inc_canon:
        merged_legacy = dict(ex)
        for k, v in inc.items():
            if v not in (None, ""):
                merged_legacy[k] = v
        return merged_legacy

    norm_ex = normalize_autopilot_payload(ex)
    norm_inc = normalize_autopilot_payload(inc, default_source=default_source)
    ex_rank = _autopilot_strength(norm_ex)
    inc_rank = _autopilot_strength(norm_inc)

    if ex_rank == 3:
        # Postojeći is_locked=True je NEPREGAZIV! Dopuni samo nedostajuće forenzičke detalje.
        winner = dict(norm_ex)
        for fld in ("tenant_domain", "tenant_id", "assigned_device_name"):
            if not winner.get(fld) and norm_inc.get(fld):
                winner[fld] = norm_inc[fld]
        winner["has_local_traces"] = bool(winner.get("has_local_traces") or norm_inc.get("has_local_traces"))
        if inc_rank == 3:
            # Oba potvrđuju zaključanost: ako novi ima bogatiji query_mode/source, evidentiraj oba izvora
            ev_sources = list(winner.get("evidence_sources") or [])
            for src_cand in (winner.get("source"), norm_inc.get("source")):
                if src_cand and src_cand != "unknown" and src_cand not in ev_sources:
                    ev_sources.append(src_cand)
            if len(ev_sources) > 1:
                winner["evidence_sources"] = ev_sources
            if winner.get("query_mode") in ("", "unknown") and norm_inc.get("query_mode") not in ("", "unknown"):
                winner["query_mode"] = norm_inc["query_mode"]
        return winner

    if inc_rank > ex_rank:
        winner = dict(norm_inc)
        for fld in ("tenant_domain", "tenant_id", "assigned_device_name"):
            if not winner.get(fld) and norm_ex.get(fld):
                winner[fld] = norm_ex[fld]
        winner["has_local_traces"] = bool(winner.get("has_local_traces") or norm_ex.get("has_local_traces"))
        return winner

    if ex_rank > inc_rank:
        winner = dict(norm_ex)
        for fld in ("tenant_domain", "tenant_id", "assigned_device_name"):
            if not winner.get(fld) and norm_inc.get(fld):
                winner[fld] = norm_inc[fld]
        winner["has_local_traces"] = bool(winner.get("has_local_traces") or norm_inc.get("has_local_traces"))
        return winner

    # Isti rang (npr. oba confirmed_free ili oba unverified): preferiraj svežiji uz čuvanje detalja
    winner = dict(norm_inc)
    for fld in ("tenant_domain", "tenant_id", "assigned_device_name"):
        if not winner.get(fld) and norm_ex.get(fld):
            winner[fld] = norm_ex[fld]
    if winner.get("query_mode") in ("", "unknown") and norm_ex.get("query_mode") not in ("", "unknown"):
        winner["query_mode"] = norm_ex["query_mode"]
    if winner.get("source") in ("", "unknown") and norm_ex.get("source") not in ("", "unknown"):
        winner["source"] = norm_ex["source"]
    winner["has_local_traces"] = bool(winner.get("has_local_traces") or norm_ex.get("has_local_traces"))
    return winner


def is_enospc_error(err: Exception) -> bool:
    """Proverava da li je izuzetak izazvan nedostatkom prostora na disku (Errno 28 / ENOSPC)."""
    if err is None:
        return False
    err_no = getattr(err, "errno", None)
    if err_no in (errno.ENOSPC, 28):
        return True
    msg = str(err).lower()
    return "[errno 28]" in msg or "no space left on device" in msg or "enospc" in msg


def log_enospc_rate_limited(prefix: str, err: Exception, interval_sec: float = 60.0, now: float = None) -> bool:
    """
    Ispisuje disk grešku na stderr uz rate-limit od max 1x na interval_sec (60s) za ENOSPC,
    kako pun disk ne bi zagušio Docker logove (IMP-36).
    Vraća True ako je poruka ispisana, False ako je potisnuta rate-limitom.
    """
    global _LAST_ENOSPC_LOG_TS
    cur_ts = float(now) if now is not None else time.time()
    if is_enospc_error(err):
        with _ENOSPC_LOG_LOCK:
            if _LAST_ENOSPC_LOG_TS > 0.0 and (cur_ts - _LAST_ENOSPC_LOG_TS) < float(interval_sec):
                return False
            _LAST_ENOSPC_LOG_TS = cur_ts
        print(f"[ERROR] {prefix}: {err} (ENOSPC rate-limited 1x/{int(interval_sec)}s)", file=sys.stderr)
        return True
    print(f"[ERROR] {prefix}: {err}", file=sys.stderr)
    return True


def cleanup_stale_tmp_files(directory: str, max_age_sec: float = 3600.0, now: float = None) -> int:
    """
    Briše bajate .tmp fajlove starije od max_age_sec (podrazumevano 1h) u zadatom direktorijumu,
    strogo bez praćenja symlinkova i bez path traversal-a (IMP-36).
    Vraća broj obrisanih .tmp fajlova.
    """
    if not directory or not os.path.isdir(directory) or os.path.islink(directory):
        return 0
    cur_ts = float(now) if now is not None else time.time()
    real_base = os.path.realpath(directory)
    removed = 0
    try:
        with os.scandir(directory) as it:
            entries = list(it)
    except OSError:
        return 0

    for entry in entries:
        try:
            name = entry.name
            if not name.endswith(".tmp") or ".." in name or "/" in name or "\\" in name:
                continue
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            full_path = entry.path
            if os.path.islink(full_path):
                continue
            real_target = os.path.realpath(full_path)
            if os.path.commonpath([real_base, real_target]) != real_base:
                continue
            st = entry.stat(follow_symlinks=False)
            if (cur_ts - float(st.st_mtime)) >= float(max_age_sec):
                os.remove(full_path)
                removed += 1
        except (OSError, ValueError):
            continue
    return removed


def _atomic_write_text(filepath: str, content: str) -> None:
    """Atomično zapisuje tekstualni sadržaj na disk preko .tmp + os.replace."""
    parent = os.path.dirname(filepath)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{filepath}.tmp"
    try:
        if os.path.islink(tmp_path) or os.path.islink(filepath):
            raise OSError(errno.ELOOP, "Odbijen upis preko simboličkog linka", filepath)
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)
    except Exception as ex:
        if os.path.exists(tmp_path) and not os.path.islink(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        if parent and is_enospc_error(ex):
            cleanup_stale_tmp_files(parent, max_age_sec=3600.0)
            log_enospc_rate_limited("Atomični upis fajla nije uspeo (disk pun)", ex)
        raise


def _atomic_write_json(filepath: str, data: dict) -> None:
    """Atomično zapisuje JSON rečnik na disk preko .tmp + os.replace."""
    _atomic_write_text(filepath, json.dumps(data, indent=2, ensure_ascii=False))


def _format_hw_ram(hw: dict) -> str:
    """Formatira podatak o RAM memoriji uz podršku za numerički ram_gb i tekstualni hw['ram']."""
    if not isinstance(hw, dict):
        return "N/A"
    ram_gb = hw.get("ram_gb")
    if ram_gb is not None and str(ram_gb).strip() not in ("", "0", "None", "N/A"):
        return f"{ram_gb} GB"
    ram_txt = str(hw.get("ram") or "").strip()
    if ram_txt and ram_txt != "N/A":
        return ram_txt
    return "N/A"


def _format_hw_disk(hw: dict) -> str:
    """Formatira podatak o disku uz podršku za disk_model/disk_size_gb i tekstualni hw['disk']."""
    if not isinstance(hw, dict):
        return "N/A"
    model = str(hw.get("disk_model") or "").strip()
    size_gb = hw.get("disk_size_gb")
    size_str = str(size_gb).strip() if size_gb is not None else ""
    if (model and model != "N/A") or (size_str and size_str not in ("0", "None", "N/A")):
        return f"{model or 'N/A'} ({size_str or 'N/A'} GB)"
    disk_txt = str(hw.get("disk") or "").strip()
    if disk_txt and disk_txt != "N/A":
        return disk_txt
    return "N/A"


def _format_hw_display(hw: dict) -> str:
    """Formatira podatak o ekranu (`hw.display`) za servisni karton (V350-04)."""
    if not isinstance(hw, dict):
        return "N/A"
    disp = hw.get("display")
    if isinstance(disp, dict):
        parts = [
            str(disp.get("label") or disp.get("classification") or "").strip(),
            str(disp.get("resolution") or "").strip(),
            str(disp.get("panel") or "").strip(),
        ]
        txt = " ".join(p for p in parts if p and p != "N/A").strip()
        return txt or "N/A"
    disp_txt = str(disp or "").strip()
    if disp_txt and disp_txt.upper() not in ("N/A", "NONE", "NULL", "UNKNOWN"):
        return disp_txt
    return "N/A"


def _parse_semver_tuple(raw_ver) -> tuple[int, int, int] | None:
    """Parsira semantičku verziju ('3.4.3', 'v3.4.2') u (major, minor, patch) ili vraća None."""
    if raw_ver is None or isinstance(raw_ver, bool):
        return None
    s = str(raw_ver).strip()
    if not s:
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", s)
    if not m:
        return None
    try:
        major = int(m.group(1))
        minor = int(m.group(2))
        patch = int(m.group(3)) if m.group(3) is not None else 0
        return (major, minor, patch)
    except (ValueError, TypeError):
        return None


def _extract_report_version_tuple(hwtest: dict, report_data: dict = None) -> tuple[int, int, int] | None:
    """Izdvaja verziju klijenta/HwTest-a iz hwtest ili report_data rečnika (IMP-41)."""
    candidates = []
    if isinstance(hwtest, dict):
        candidates.extend([
            hwtest.get("app_version"),
            hwtest.get("version"),
            hwtest.get("wis_version"),
        ])
    if isinstance(report_data, dict):
        candidates.extend([
            report_data.get("wis_version"),
            report_data.get("app_version"),
            report_data.get("version"),
        ])
        nested = report_data.get("latest_report")
        if isinstance(nested, dict):
            candidates.extend([
                nested.get("wis_version"),
                nested.get("app_version"),
                nested.get("version"),
            ])
            nested_hw = nested.get("hwtest")
            if isinstance(nested_hw, dict):
                candidates.extend([
                    nested_hw.get("app_version"),
                    nested_hw.get("version"),
                    nested_hw.get("wis_version"),
                ])
    for cand in candidates:
        vt = _parse_semver_tuple(cand)
        if vt is not None:
            return vt
    return None


def _has_explicit_manual_skip_reason(hwtest: dict, report_data: dict = None) -> bool:
    """Proverava da li postoji eksplicitan manual_skip_reason na nivou izveštaja, hwtest bloka ili pojedinačnog testa."""
    if isinstance(hwtest, dict):
        if str(hwtest.get("manual_skip_reason") or "").strip():
            return True
        summary = hwtest.get("summary")
        if isinstance(summary, dict) and str(summary.get("manual_skip_reason") or "").strip():
            return True
        tests = hwtest.get("tests")
        if isinstance(tests, list):
            for t in tests:
                if isinstance(t, dict) and str(t.get("manual_skip_reason") or "").strip():
                    return True
    if isinstance(report_data, dict):
        if str(report_data.get("manual_skip_reason") or "").strip():
            return True
        nested = report_data.get("latest_report")
        if isinstance(nested, dict) and str(nested.get("manual_skip_reason") or "").strip():
            return True
    return False


def _has_skipped_interactive_hwtests(hwtest, report_data: dict = None) -> bool:
    """
    Proverava da li u `hwtest.tests` postoje preskočeni ili nezavršeni interaktivni testovi.
    Prema IMP-41 (3A): strogo spuštanje na NEEDS_SERVICE primenjuje se na izveštaje sa verzijom >= 3.4.3
    (ili kada postoji eksplicitan `manual_skip_reason`), dok istorijski v3.4.0–v3.4.2 izveštaji
    zadržavaju svoj status (READY_WITH_NOTE za PASS_WITH_SKIP).
    """
    if not isinstance(hwtest, dict):
        return False
    ver_tuple = _extract_report_version_tuple(hwtest, report_data)
    has_manual_reason = _has_explicit_manual_skip_reason(hwtest, report_data)
    if ver_tuple is not None and ver_tuple < (3, 4, 3) and not has_manual_reason:
        return False
    tests = hwtest.get("tests")
    if not isinstance(tests, list):
        return False
    for test in tests:
        if not isinstance(test, dict):
            continue
        if test.get("automated") is False:
            st = str(test.get("status") or "").strip().upper()
            if st in ("SKIP", "PENDING"):
                return True
    return False


_LOG_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_LOG_DOT_DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.20\d{2})\b")


def _extract_report_date(rec: dict, nested: dict):
    """Izdvaja datum izveštaja (`date`) iz timestamp/completed_at polja ili današnjeg datuma."""
    for src in (rec, nested):
        if not isinstance(src, dict):
            continue
        for k in ("timestamp", "completed_at", "started_at"):
            raw = str(src.get(k) or "").strip()
            if not raw:
                continue
            m = _LOG_ISO_DATE_RE.search(raw)
            if m:
                try:
                    return datetime.strptime(m.group(1), "%Y-%m-%d").date()
                except ValueError:
                    pass
    return datetime.now().date()


def _extract_line_date(err_text: str):
    """Izdvaja datum iz log linije ako postoji (YYYY-MM-DD ili DD.MM.YYYY)."""
    m_iso = _LOG_ISO_DATE_RE.search(err_text)
    if m_iso:
        try:
            return datetime.strptime(m_iso.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass
    m_dot = _LOG_DOT_DATE_RE.search(err_text)
    if m_dot:
        try:
            return datetime.strptime(m_dot.group(1), "%d.%m.%Y").date()
        except ValueError:
            pass
    return None


def _apps_have_real_failures(apps) -> bool:
    """Proverava da li u `apps` (dict ili list) ima neuspelih aplikacija, izuzimajući 'License' (V350-07)."""
    if isinstance(apps, dict):
        for app_name, app_st in apps.items():
            if str(app_name or "").strip().lower() == "license":
                continue
            st_norm = str(app_st or "").strip().upper()
            if st_norm in ("ERROR", "FAIL", "FAILED", "CRITICAL", "ERR") or st_norm.startswith(("ERROR", "FAIL")):
                return True
    elif isinstance(apps, list):
        for item in apps:
            if isinstance(item, dict):
                item_id = str(item.get("id") or item.get("name") or "").strip().lower()
                if item_id == "license":
                    continue
                st_norm = str(item.get("status") or "").strip().upper()
                if st_norm in ("ERROR", "FAIL", "FAILED", "CRITICAL", "ERR") or st_norm.startswith(("ERROR", "FAIL")):
                    return True
    return False


def _filter_stale_session_errors(rec: dict, nested: dict, errors_list: list) -> list:
    """
    IMP-66: Za status == 'COMPLETED' gde su aplikacije čiste (ne računajući 'License')
    i hwtest je bez FAIL/preskočenih interaktivnih testova, filtrira zastarele log greške
    od prethodnih dana / starih sesija da ne izazivaju lažni NEEDS_SERVICE.
    """
    if not errors_list:
        return []
    nested_d = nested if isinstance(nested, dict) else {}
    status_raw = str(rec.get("status") if rec.get("status") is not None else nested_d.get("status") or "").strip().upper()
    if status_raw != "COMPLETED":
        return list(errors_list)

    apps = rec.get("apps")
    if apps is None:
        apps = nested_d.get("apps")
    if _apps_have_real_failures(apps):
        return list(errors_list)

    hwtest = rec.get("hwtest")
    if hwtest is None:
        hwtest = nested_d.get("hwtest")
    if isinstance(hwtest, dict):
        summary = hwtest.get("summary")
        overall = str(summary.get("overall") or "").strip().upper() if isinstance(summary, dict) else ""
        if overall == "FAIL" or hwtest.get("passed") is False:
            return list(errors_list)
        if _has_skipped_interactive_hwtests(hwtest, report_data=rec):
            return list(errors_list)

    report_date = _extract_report_date(rec, nested_d)
    cur_sid = str(rec.get("install_session_id") or nested_d.get("install_session_id") or "").strip()

    filtered = []
    for item in errors_list:
        txt = str(item or "").strip()
        if not txt:
            continue
        if cur_sid:
            m_sid = re.search(r"\[SESSION:([^\]]+)\]", txt, re.IGNORECASE)
            if m_sid and m_sid.group(1).strip() != cur_sid:
                continue
        line_date = _extract_line_date(txt)
        if line_date is not None and report_date is not None and line_date < report_date:
            continue
        filtered.append(item)
    return filtered


def _has_failed_apps_or_errors(rec: dict, nested: dict) -> bool:
    """
    Proverava da li `apps` sadrži aplikaciju sa ERROR/FAIL statusom (izuzev 'License' — V350-07)
    ili `errors` sadrži aktivne greške (uz IMP-66 filtriranje zastarelih log linija).
    """
    apps = rec.get("apps")
    if apps is None and isinstance(nested, dict):
        apps = nested.get("apps")
    if _apps_have_real_failures(apps):
        return True

    errors = rec.get("errors")
    if errors is None and isinstance(nested, dict):
        errors = nested.get("errors")
    if isinstance(errors, list):
        active_errors = _filter_stale_session_errors(rec, nested, errors)
        if any(str(e or "").strip() for e in active_errors):
            return True
    elif isinstance(errors, str) and bool(errors.strip()):
        active_errors = _filter_stale_session_errors(rec, nested, [errors])
        if any(str(e or "").strip() for e in active_errors):
            return True
    if rec.get("has_errors") is True or (isinstance(nested, dict) and nested.get("has_errors") is True):
        return True
    return False


def compute_handover_status(rec: dict) -> str:
    """
    Računa jedinstveni kanonski status spremnosti uređaja za predaju kupcu:
    - FAILED: kritični neuspeh, KVAR_POTVRDJEN (*KVAR*) ili propala anti-leak / security provera
    - NEEDS_SERVICE: termalno pregrevanje (THERMAL_CRITICAL), HwTest FAIL, preskočeni interaktivni testovi (v3.4.3+),
      aplikacija u ERROR/FAIL stanju, zabeležene greške, nedostajući latest_report u Fazi 6 ili NEEDS_ATTENTION
    - READY_WITH_NOTE: završeno uz napomenu (WARN / SENSOR_UNAVAILABLE / PASS_WITH_SKIP automatskih ili pre-v3.4.3 testova / servisne beleške)
    - READY: potpuno spreman bez primedbi
    """
    if not isinstance(rec, dict):
        return "NEEDS_SERVICE"

    nested = rec.get("latest_report") if isinstance(rec.get("latest_report"), dict) else {}

    def _pick(key: str):
        val = rec.get(key)
        if val is None and isinstance(nested, dict):
            val = nested.get(key)
        return val

    status_raw = str(_pick("status") or "").strip().upper()
    dep_raw = str(_pick("deployment_status") or "").strip().upper()
    agy_raw = str(_pick("agy_status") or "").strip().upper()
    lbl_raw = str(_pick("status_label") or "").strip()
    lbl_upper = lbl_raw.upper()
    diag = diagnostics_contract(rec if "diagnostics_status" in rec or "max_cpu_temp_c" in rec else nested)
    diag_st = diag.get("diagnostics_status", "NOT_VERIFIED")

    hwtest = _pick("hwtest")
    hwtest_overall = ""
    if isinstance(hwtest, dict):
        summary = hwtest.get("summary")
        if isinstance(summary, dict):
            hwtest_overall = str(summary.get("overall") or "").strip().upper()
        elif hwtest.get("passed") is False:
            hwtest_overall = "FAIL"

    has_skipped_interactive = _has_skipped_interactive_hwtests(hwtest, report_data=rec)
    has_app_or_rec_errors = _has_failed_apps_or_errors(rec, nested)

    phase_val = _pick("phase")
    has_saved_report = (
        (isinstance(rec.get("latest_report"), dict) and bool(rec.get("latest_report")))
        or bool(rec.get("latest_report_file"))
        or bool(rec.get("_has_in_memory_report"))
    )
    is_missing_terminal_report = (
        lbl_raw in ("Zavrseno", "Završeno")
        and not has_saved_report
        and (
            phase_val in (6, "6")
            or "latest_report" in rec
            or (not status_raw and not dep_raw)
        )
    )

    anti_leak = _pick("anti_leak_verified")
    sec_hardening = _pick("security_hardening_verified")
    handover_ready = _pick("handover_ready")

    ap_raw = _pick("autopilot")
    ap_locked = False
    ap_unverified = False
    if isinstance(ap_raw, dict) and ap_raw:
        if has_canonical_autopilot_fields(ap_raw) or _ap_clean_str(ap_raw.get("status"), 64).upper() in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT"):
            ap_norm = normalize_autopilot_payload(ap_raw)
            if ap_norm["is_locked"] or ap_norm["binary_verdict"] == "IMA_AUTOPILOT":
                ap_locked = True
            elif ap_norm["binary_verdict"] == "NIJE_PROVERENO":
                ap_unverified = True

    if (
        status_raw in ("ERROR", "FAILED", "CRITICAL", "CRITICAL_ISSUE", "KVAR_POTVRDJEN")
        or "KVAR" in status_raw
        or "KVAR" in dep_raw
        or "KVAR" in agy_raw
        or lbl_raw == "Kvar (AGY)"
        or "KVAR" in lbl_upper
        or anti_leak is False
        or sec_hardening is False
    ):
        return "FAILED"

    if (
        diag_st == "THERMAL_CRITICAL"
        or hwtest_overall == "FAIL"
        or has_skipped_interactive
        or dep_raw == "NEEDS_ATTENTION"
        or status_raw == "NEEDS_ATTENTION"
        or handover_ready is False
        or has_app_or_rec_errors
        or is_missing_terminal_report
        or ap_locked
    ):
        return "NEEDS_SERVICE"

    notes = _pick("notes")
    thermal_note = str(_pick("thermal_note") or "").strip()
    manual_driver_bypass = _parse_optional_bool(_pick("manual_driver_bypass")) is True
    if not manual_driver_bypass and isinstance(hwtest, dict):
        manual_driver_bypass = _parse_optional_bool(hwtest.get("manual_driver_bypass")) is True
    has_notes = bool(thermal_note) or manual_driver_bypass or (isinstance(notes, list) and any(str(x).strip() for x in notes)) or (isinstance(notes, str) and bool(notes.strip()))

    if (
        diag_st in ("WARN", "SENSOR_UNAVAILABLE", "ERROR", "CANCELLED")
        or hwtest_overall == "PASS_WITH_SKIP"
        or has_notes
        or ap_unverified
    ):
        return "READY_WITH_NOTE"

    if status_raw in ("COMPLETED", "SUCCESS", "OK", "DONE") or dep_raw in ("DONE", "READY", "COMPLETED") or lbl_raw in ("Zavrseno", "Završeno", "Servisiran (AGY)"):
        return "READY"

    return "READY_WITH_NOTE" if has_notes else "NEEDS_SERVICE"


def diagnostics_contract(data):
    """Normalizuj primljeni rezultat bez proglašavanja odsutnog testa uspešnim."""
    status = str(data.get('diagnostics_status') or 'NOT_VERIFIED').upper()
    allowed = {'OK', 'WARN', 'SENSOR_UNAVAILABLE', 'ERROR', 'CANCELLED', 'NOT_VERIFIED', 'THERMAL_CRITICAL'}
    if status not in allowed:
        status = 'NOT_VERIFIED'
    try:
        raw_temp = data.get('max_cpu_temp_c', data.get('max_cpu_temp', 0))
        temperature = float(raw_temp) if not isinstance(raw_temp, bool) else 0
    except (ValueError, TypeError):
        temperature = 0
    if data.get('emergency_abort') is True or temperature >= 95:
        status = 'THERMAL_CRITICAL'
    verified = status == 'OK' and data.get('cooling_verified') is True and data.get('manual_check_required') is not True
    manual = not verified
    if status == 'OK' and not verified:
        status = 'NOT_VERIFIED'
    messages = {
        'OK': 'Hlađenje automatski provereno prema rezultatu klijenta.',
        'SENSOR_UNAVAILABLE': 'Temperatura nije izmerena; potrebna ručna provera hlađenja.',
        'THERMAL_CRITICAL': 'NAPOMENA: Kritično pregrevanje procesora (>= 95°C) — sačuvano u izveštaju za servis hlađenja.',
        'WARN': 'Dijagnostičko upozorenje; potrebna servisna provera.',
        'ERROR': 'Dijagnostika je završena greškom; potrebna ručna provera.',
        'CANCELLED': 'Dijagnostika je prekinuta; potrebna ručna provera.',
        'NOT_VERIFIED': 'Hlađenje nije potvrđeno; potrebna ručna provera.',
    }
    return {'diagnostics_status': status, 'cooling_verified': verified,
            'manual_check_required': manual, 'diagnostics_summary': messages[status]}


_PRODUCT_KEY_PATTERN = re.compile(
    r"(?<![A-Za-z0-9-])(?:[A-Za-z0-9]{5}-){4}([A-Za-z0-9]{5})(?![A-Za-z0-9-])"
)


def _mask_license_keys(value):
    """Maskira 25-karakterne product ključeve (XXXXX-XXXXX-XXXXX-XXXXX-XXXXX) u tekstu i strukturama."""
    if isinstance(value, str):
        return _PRODUCT_KEY_PATTERN.sub(r"*****-*****-*****-*****-" + r"\1", value)
    if isinstance(value, dict):
        return {k: _mask_license_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_license_keys(item) for item in value]
    return value


def _parse_optional_bool(val):
    """Bezbedno konvertuje opcioni boolean iz payload-a u True/False/None."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in ("true", "1", "yes", "da", "ok", "licensed", "activated"):
            return True
        if norm in ("false", "0", "no", "ne", "unlicensed", "not_activated"):
            return False
    return None


def _extract_license_summary(report_data: dict):
    """
    Izdvaja status licenciranja (Windows & Office) iz payload-a izveštaja,
    uz fallback na `licenses` rečnik i obavezno maskiranje product ključeva.
    Vraća None kada izveštaj nema nijedno polje o licenciranju (povratna kompatibilnost).
    """
    if not isinstance(report_data, dict):
        return None

    licenses = report_data.get("licenses") if isinstance(report_data.get("licenses"), dict) else {}

    def _pick_bool(top_key: str, *license_keys):
        if top_key in report_data and report_data[top_key] is not None:
            parsed = _parse_optional_bool(report_data[top_key])
            if parsed is not None:
                return parsed
        for lk in license_keys:
            if lk in licenses and licenses[lk] is not None:
                parsed = _parse_optional_bool(licenses[lk])
                if parsed is not None:
                    return parsed
        return None

    def _pick_text(top_key: str, *license_keys) -> str:
        if top_key in report_data and report_data[top_key] is not None:
            txt = str(report_data[top_key]).strip()
            if txt:
                return _mask_license_keys(txt)
        for lk in license_keys:
            if lk in licenses and licenses[lk] is not None:
                txt = str(licenses[lk]).strip()
                if txt:
                    return _mask_license_keys(txt)
        return ""

    win_act = _pick_bool("windows_activated", "windows_activated", "windows")
    win_oa3 = _pick_bool("windows_oa3_present", "windows_oa3_present", "oa3_present")
    win_edition = _pick_text("windows_edition", "windows_edition")
    win_method = _pick_text("windows_license_method", "windows_license_method")
    win_detail = _pick_text("windows_license_detail", "windows_license_detail")
    off_inst = _pick_bool("office_installed", "office_installed")
    off_act = _pick_bool("office_activated", "office_activated", "office")
    method = _pick_text("office_license_method", "office_license_method", "method")
    detail = _pick_text("office_license_detail", "office_license_detail", "detail")
    mode = _pick_text("office_activation_mode", "office_activation_mode", "mode")

    has_any = any([
        win_act is not None,
        win_oa3 is not None,
        bool(win_edition),
        bool(win_method),
        bool(win_detail),
        off_inst is not None,
        off_act is not None,
        bool(method),
        bool(detail),
        bool(mode),
    ])
    if not has_any:
        return None

    if win_act is True:
        win_label = "✅ Licenciran"
    elif win_act is False:
        win_label = "⚠️ Nije aktiviran"
    else:
        win_label = "Nepoznato"

    mode_norm = mode.strip().lower()
    method_norm = method.strip().lower()
    if off_inst is False:
        off_label = "Nije instaliran"
    elif off_act is True:
        off_label = "✅ Licenciran"
    elif mode_norm == "skip" or method_norm == "skip":
        off_label = "Preskočeno (Skip)"
    elif off_act is False:
        off_label = "⚠️ Nije aktiviran"
    else:
        off_label = "Nepoznato"

    return {
        "windows_activated": win_act,
        "windows_oa3_present": win_oa3,
        "windows_edition": win_edition,
        "windows_license_method": win_method,
        "windows_license_detail": win_detail,
        "office_installed": off_inst,
        "office_activated": off_act,
        "office_license_method": method,
        "office_license_detail": detail,
        "office_activation_mode": mode,
        "windows_status_label": win_label,
        "office_status_label": off_label,
    }


def _sanitize_report_license_fields(payload: dict) -> dict:
    """Vraća kopiju izveštaja sa maskiranim eventualnim product ključevima u poljima licenciranja."""
    if not isinstance(payload, dict):
        return payload
    sanitized = dict(payload)
    for key in (
        "windows_license_detail",
        "windows_license_method",
        "windows_edition",
        "windows_product_key",
        "WindowsProductKey",
        "office_license_detail",
        "office_license_method",
        "office_activation_mode",
        "office_product_key",
        "OfficeProductKey",
        "product_key",
        "licenses",
    ):
        if key in sanitized and sanitized[key] is not None:
            sanitized[key] = _mask_license_keys(sanitized[key])
    if isinstance(sanitized.get("latest_report"), dict):
        sanitized["latest_report"] = _sanitize_report_license_fields(sanitized["latest_report"])
    return sanitized


def is_partial_hwtest_payload(payload: dict) -> bool:
    """
    Vraća True ako je payload parcijalni HwTest izveštaj iz Faze 5 (`is_partial_hwtest=True`
    ili `report_stage='phase5_hwtest'`), koji ne sme kreirati ili pregaziti završni karton (IMP-94b).
    """
    if not isinstance(payload, dict):
        return False
    raw_flag = payload.get("is_partial_hwtest")
    if raw_flag is True:
        return True
    if isinstance(raw_flag, str) and raw_flag.strip().lower() in ("true", "1", "yes"):
        return True
    stage = str(payload.get("report_stage") or "").strip().lower()
    return stage in ("phase5_hwtest", "phase5", "partial_hwtest")


def _app_status_rank(val) -> int:
    """Rangira jačinu statusa aplikacije: 3=potvrđeni OK, 2=WARN/ERROR/SKIP, 1=False/WAIT/prazno."""
    if val is True:
        return 3
    if val is False or val is None:
        return 1
    s_up = str(val).strip().upper()
    if s_up in ("OK", "COMPLETED", "SUCCESS", "TRUE", "INSTALLED"):
        return 3
    if s_up in ("", "FALSE", "WAIT", "WAITING", "PENDING", "N/A", "NONE", "NULL", "UNKNOWN"):
        return 1
    return 2


def merge_app_statuses(existing_apps, incoming_apps):
    """
    IMP-94 / IMP-94b: Spaja mape/liste statusa aplikacija tako da prazan ili all-False/WAIT
    sekundarni payload NIKADA ne pregazi već potvrđene 'OK' (ni druge validne) statuse aplikacija,
    uz case-insensitive deduplikaciju ključeva (npr. 'Chrome' vs 'chrome').
    """
    if isinstance(existing_apps, dict) and existing_apps:
        ex_dict = dict(existing_apps)
    elif isinstance(existing_apps, list) and existing_apps:
        ex_dict = {}
        for item in existing_apps:
            if isinstance(item, dict):
                nm = str(item.get("name") or item.get("id") or "").strip()
                if nm:
                    ex_dict[nm] = item.get("status")
            elif item is not None:
                ex_dict[str(item)] = "OK"
    else:
        ex_dict = {}

    if isinstance(incoming_apps, dict):
        inc_items = list(incoming_apps.items())
    elif isinstance(incoming_apps, list):
        inc_items = []
        for item in incoming_apps:
            if isinstance(item, dict):
                nm = str(item.get("name") or item.get("id") or "").strip()
                if nm:
                    inc_items.append((nm, item.get("status")))
            elif item is not None:
                inc_items.append((str(item), "OK"))
    else:
        inc_items = []

    if not ex_dict:
        if isinstance(incoming_apps, list):
            return list(incoming_apps)
        return dict(incoming_apps) if isinstance(incoming_apps, dict) else {}

    if not inc_items:
        return ex_dict if isinstance(existing_apps, dict) else list(existing_apps)

    # Ako dolazni payload ima samo False/WAIT/prazne vrednosti a postojeći ima potvrđene statuse, zadrži postojeći
    ex_has_real = any(_app_status_rank(v) >= 2 for v in ex_dict.values())
    inc_has_real = any(_app_status_rank(v) >= 2 for _, v in inc_items)
    if ex_has_real and not inc_has_real:
        return ex_dict if isinstance(existing_apps, dict) else list(existing_apps)

    merged = dict(ex_dict)
    low_to_key = {str(k).strip().lower(): k for k in merged.keys()}
    for raw_k, inc_v in inc_items:
        k_str = str(raw_k).strip()
        if not k_str:
            continue
        k_low = k_str.lower()
        inc_rank = _app_status_rank(inc_v)
        if k_low in low_to_key:
            canon_k = low_to_key[k_low]
            ex_rank = _app_status_rank(merged.get(canon_k))
            # Potvrđeni OK (rank 3) nikada se ne gazi nižim rangom (False/WAIT/itd.)
            if ex_rank == 3 and inc_rank < 3:
                continue
            if ex_rank >= 2 and inc_rank <= 1:
                continue
            if inc_rank > ex_rank:
                merged[canon_k] = inc_v
        else:
            if ex_has_real and inc_rank <= 1:
                continue
            merged[k_str] = inc_v
            low_to_key[k_low] = k_str

    return merged


def _format_app_status_cell(app_st) -> str:
    """Formatira status aplikacije za Markdown tabelu uz eksplicitnu podršku za boolean vrednosti (IMP-94)."""
    if app_st is True:
        return "✅ OK"
    if app_st is False:
        return "❌ Nedostaje"
    if app_st is None:
        return "⏳ N/A"
    s_norm = str(app_st).strip()
    s_up = s_norm.upper()
    if s_up == "TRUE":
        return "✅ OK"
    if s_up == "FALSE":
        return "❌ Nedostaje"
    if s_up in ("COMPLETED", "OK", "SUCCESS"):
        return f"✅ {s_norm}"
    if s_up in ("FAILED", "ERROR", "FAIL", "ERR", "MISSING", "NEDOSTAJE"):
        return f"❌ {s_norm}"
    return f"⏳ {s_norm}"


def _is_empty_or_placeholder_report_hw_val(val) -> bool:
    if val is None or isinstance(val, bool):
        return True
    if isinstance(val, (int, float)):
        return val <= 0
    s = str(val).strip().lower()
    return s in (
        "", "n/a", "na", "unknown", "none", "null", "0",
        "to be filled by o.e.m.", "default string", "system product name",
        "system serial number", "genericpc", "nepoznato",
    )


def merge_hw_report_dicts(existing_hw: dict, incoming_hw: dict) -> dict:
    """Spaja hardverske rečnike tako da cpu=None/prazni/UNKNOWN podaci nikada ne pregaze popunjene."""
    merged = {}
    if isinstance(existing_hw, dict):
        for k, v in existing_hw.items():
            if not _is_empty_or_placeholder_report_hw_val(v):
                merged[k] = v
    if isinstance(incoming_hw, dict):
        for k, v in incoming_hw.items():
            if _is_empty_or_placeholder_report_hw_val(v):
                continue
            if k not in merged or _is_empty_or_placeholder_report_hw_val(merged.get(k)):
                merged[k] = v
    return merged


def merge_report_payloads(existing_rep: dict, incoming_rep: dict) -> dict:
    """
    Spaja postojeći i dolazni servisni izveštaj uz strogu zaštitu (IMP-94 / IMP-94b):
    - nikada ne gazi potvrđene 'OK' statuse aplikacija praznim/all-False payload-om,
    - nikada ne gazi popunjene hardware podatke sa cpu=None/praznim vrednostima,
    - čuva duže trajanje i validni diagnostics_status.
    """
    merged = dict(existing_rep) if isinstance(existing_rep, dict) else {}
    inc = incoming_rep if isinstance(incoming_rep, dict) else {}

    def _pick_dur(rep: dict) -> int:
        d = rep.get("duration_seconds", 0)
        try:
            d_int = int(float(d or 0))
        except (ValueError, TypeError):
            d_int = 0
        if d_int > 0:
            return d_int
        return 0

    old_dur = _pick_dur(merged)
    new_dur = _pick_dur(inc)

    for k, v in inc.items():
        if k in ("duration_seconds", "duration_formatted", "duration", "apps", "hw", "hardware", "autopilot", "image_type", "wim_version", "is_partial_hwtest", "report_stage"):
            continue
        if isinstance(v, dict):
            old_v = merged.get(k)
            if isinstance(old_v, dict) and old_v:
                if v:
                    sub = dict(old_v)
                    for sk, sv in v.items():
                        if sv not in (None, "", []):
                            sub[sk] = sv
                    merged[k] = sub
            elif v:
                merged[k] = dict(v)
        elif k in ("errors", "notes"):
            old_list = merged.get(k)
            if isinstance(v, list) and v:
                if isinstance(old_list, list) and old_list:
                    comb = list(old_list)
                    for item in v:
                        if item not in comb:
                            comb.append(item)
                    merged[k] = comb
                else:
                    merged[k] = list(v)
        elif v not in (None, ""):
            if k == "diagnostics_status" and merged.get(k) == "THERMAL_CRITICAL":
                continue
            if k == "diagnostics_status" and str(v).upper() == "NOT_VERIFIED" and str(merged.get(k) or "").upper() not in ("", "NOT_VERIFIED"):
                continue
            if k == "cooling_verified" and merged.get(k) is True and v is False and str(merged.get("diagnostics_status") or "").upper() == "OK":
                continue
            if k in ("serial_number", "chassis", "computer_name", "device_id") and _is_empty_or_placeholder_report_hw_val(v) and not _is_empty_or_placeholder_report_hw_val(merged.get(k)):
                continue
            if k == "device_id" and str(merged.get(k) or "").upper().startswith("TK-") and not str(v).upper().startswith("TK-"):
                continue
            merged[k] = v

    # Apps zaštita
    merged["apps"] = merge_app_statuses(merged.get("apps"), inc.get("apps"))

    # IMP-114 Autopilot zaštita integriteta (jednom potvrđen is_locked=True se nikada ne gazi)
    merged_ap = merge_autopilot_status(merged.get("autopilot"), inc.get("autopilot"))
    if merged_ap:
        merged["autopilot"] = merged_ap

    # IMP-112 Profil slike (image_type / wim_version)
    ex_img_t, ex_wim_v, ex_img_exp = extract_image_profile(merged)
    in_img_t, in_wim_v, in_img_exp = extract_image_profile(inc)
    if ex_img_exp or in_img_exp or ex_wim_v != "unknown" or in_wim_v != "unknown" or "image_type" in merged or "image_type" in inc:
        img_type, wim_ver = merge_image_profile(merged, inc)
        merged["image_type"] = img_type
        merged["wim_version"] = wim_ver

    # Hardware zaštita (spoji i hw i hardware blokove)
    old_hw = merge_hw_report_dicts(
        merged.get("hw") if isinstance(merged.get("hw"), dict) else {},
        merged.get("hardware") if isinstance(merged.get("hardware"), dict) else {},
    )
    inc_hw = merge_hw_report_dicts(
        inc.get("hw") if isinstance(inc.get("hw"), dict) else {},
        inc.get("hardware") if isinstance(inc.get("hardware"), dict) else {},
    )
    final_hw = merge_hw_report_dicts(old_hw, inc_hw)
    if final_hw:
        merged["hw"] = final_hw

    if new_dur > old_dur:
        merged["duration_seconds"] = new_dur
        if inc.get("duration_formatted") and inc.get("duration_formatted") != "N/A":
            merged["duration_formatted"] = inc["duration_formatted"]
        else:
            merged["duration_formatted"] = f"{new_dur // 60}m {new_dur % 60:02d}s"
    elif old_dur > 0:
        merged["duration_seconds"] = old_dur
        if not merged.get("duration_formatted") or merged.get("duration_formatted") == "N/A":
            merged["duration_formatted"] = f"{old_dur // 60}m {old_dur % 60:02d}s"

    merged.update(diagnostics_contract(merged))
    return merged


def generate_markdown_report(report_data: dict) -> str:
    """Generiše čitak i profesionalan Markdown servisni karton iz JSON izveštaja."""
    dev_id = report_data.get("device_id", "N/A")
    comp_name = report_data.get("computer_name", dev_id)
    chassis = report_data.get("chassis", "Desktop")
    serial = report_data.get("serial_number", "N/A")
    status = report_data.get("status", "COMPLETED")
    dur_sec = report_data.get("duration_seconds", 0)
    try:
        dur_sec = int(dur_sec)
    except (ValueError, TypeError):
        dur_sec = 0

    minutes = dur_sec // 60
    seconds = dur_sec % 60
    dur_str = report_data.get("duration_formatted") or f"{minutes}m {seconds:02d}s"
    timestamp = report_data.get("timestamp") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    status_icon = "✅" if status.upper() in ("SUCCESS", "COMPLETED", "OK") else ("⚠️" if status.upper() == "WARNING" else "❌")
    diagnostics = diagnostics_contract(report_data)
    handover_status = compute_handover_status(report_data)
    if (diagnostics['manual_check_required'] or handover_status != "READY") and status_icon == '✅':
        status_icon = '⚠️' if handover_status != "FAILED" else '❌'

    img_type, wim_ver, has_explicit_img = extract_image_profile(report_data)

    lines = [
        f"# {status_icon} WIS Service | Završni Servisni Izveštaj",
        "",
        "## 💻 Informacije o Računaru",
        "",
        f"- **ID Uređaja:** `{dev_id}`",
        f"- **Naziv Računara:** `{comp_name}`",
        f"- **Tip Kućišta (Chassis):** {chassis}",
        f"- **Serijski Broj:** `{serial}`",
        f"- **Status Instalacije:** **{status}**",
        f"- **Status Predaje (Handover):** `{handover_status}`",
        f"- **Ukupno Trajanje:** {dur_str} ({dur_sec} s)",
        f"- **Vreme Izveštaja:** {timestamp}",
    ]
    if has_explicit_img or wim_ver != "unknown":
        lines.append(f"- **Tip WIM Slike:** `{img_type}` (WIM verzija: `{wim_ver}`)")

    lines.extend([
        "",
        "## Dijagnostika hlađenja",
        f"- **Rezultat:** {diagnostics['diagnostics_status']}",
        f"- **Automatski provereno:** {'Da' if diagnostics['cooling_verified'] else 'Ne'}",
        f"- **Ručna provera potrebna:** {'Da' if diagnostics['manual_check_required'] else 'Ne'}",
        diagnostics['diagnostics_summary'],
    ])

    raw_ap = report_data.get("autopilot")
    if isinstance(raw_ap, dict) and raw_ap:
        ap_norm = normalize_autopilot_payload(raw_ap)
        if ap_norm["binary_verdict"] == "IMA_AUTOPILOT" or ap_norm["is_locked"]:
            ap_badge = "🔴 IMA AUTOPILOT (ZAKLJUČAN)"
        elif ap_norm["binary_verdict"] == "NEMA_AUTOPILOT" and ap_norm["confirmed_free"]:
            ap_badge = "🟢 NEMA AUTOPILOT (Potvrđeno slobodan)"
        else:
            ap_badge = "⚠️ NIJE PROVERENO (Potrebna mrežna OOBE/ZTD provera)"

        lines.extend([
            "",
            "---",
            "",
            "## 🛡️ Windows Autopilot Status",
            "",
            f"- **Binarni Ishod:** {ap_badge}",
            f"- **Verdict:** `{ap_norm['binary_verdict']}`",
            f"- **Nivo Statusa:** `{ap_norm['status_level']}`",
            f"- **Matrični Kod:** `{ap_norm['matrix_code']}`",
            f"- **Zaključan (is_locked):** {'Da' if ap_norm['is_locked'] else 'Ne'}",
            f"- **Potvrđeno Slobodan (confirmed_free):** {'Da' if ap_norm['confirmed_free'] else 'Ne'}",
            f"- **Lokalni Tragovi (has_local_traces):** {'Da' if ap_norm['has_local_traces'] else 'Ne'}",
            f"- **Režim Provere (query_mode):** `{ap_norm['query_mode']}`",
            f"- **Izvor Nalaza (source):** `{ap_norm['source']}`",
        ])
        if ap_norm.get("tenant_domain"):
            lines.append(f"- **Tenant Domen:** `{ap_norm['tenant_domain']}`")
        if ap_norm.get("tenant_id"):
            lines.append(f"- **Tenant ID:** `{ap_norm['tenant_id']}`")
        if ap_norm.get("assigned_device_name"):
            lines.append(f"- **Dodeljeni Naziv Uređaja:** `{ap_norm['assigned_device_name']}`")

    lines.extend([
        "",
        "---",
        "",
        "## 📦 Status Instalacije Aplikacija",
        "",
        "| Aplikacija | Status |",
        "| :--- | :--- |",
    ])

    apps = report_data.get("apps", {})
    if isinstance(apps, dict) and apps:
        for app, app_st in apps.items():
            lines.append(f"| {app} | {_format_app_status_cell(app_st)} |")
    elif isinstance(apps, list) and apps:
        for app in apps:
            if isinstance(app, dict):
                app_name = app.get("name", "Unknown")
                app_st = app.get("status", "N/A")
                lines.append(f"| {app_name} | {_format_app_status_cell(app_st)} |")
            else:
                lines.append(f"| {app} | ✅ Instalirano |")
    else:
        lines.append("| Nema podataka o aplikacijama | - |")

    lic_summary = _extract_license_summary(report_data)
    if lic_summary:
        lines.extend([
            "",
            "---",
            "",
            "## 🔑 Status Licenciranja (Windows & Office)",
            "",
            f"- **Windows Status:** {lic_summary['windows_status_label']}",
        ])
        if lic_summary["windows_edition"]:
            lines.append(f"- **Windows Edicija:** {lic_summary['windows_edition']}")
        if lic_summary["windows_oa3_present"] is not None:
            oa3_label = "Prisutan" if lic_summary["windows_oa3_present"] else "Nije pronađen"
            lines.append(f"- **BIOS OA3x OEM Ključ:** {oa3_label}")
        if lic_summary["windows_license_method"]:
            lines.append(f"- **Metod Aktivacije (Windows):** {lic_summary['windows_license_method']}")
        if lic_summary["windows_license_detail"]:
            lines.append(f"- **Detalji Licenciranja (Windows):** {lic_summary['windows_license_detail']}")
        lines.append(f"- **Office Status:** {lic_summary['office_status_label']}")
        if lic_summary["office_activation_mode"]:
            lines.append(f"- **Režim Aktivacije (Office):** {lic_summary['office_activation_mode']}")
        if lic_summary["office_license_method"]:
            lines.append(f"- **Metod Aktivacije (Office):** {lic_summary['office_license_method']}")
        if lic_summary["office_license_detail"]:
            lines.append(f"- **Detalji Licenciranja:** {lic_summary['office_license_detail']}")

    lines.extend([
        "",
        "---",
        "",
        "## ⚠️ Greške i Upozorenja",
        "",
    ])

    errors = report_data.get("errors", [])
    if isinstance(errors, list) and errors:
        for err in errors:
            lines.append(f"- 🔴 {err}")
    elif isinstance(errors, str) and errors.strip():
        lines.append(f"- 🔴 {errors}")
    else:
        lines.append("✓ Nema zabeleženih grešaka tokom procesa instalacije.")

    note_items = []
    raw_thermal_note = str(report_data.get("thermal_note") or "").strip()
    if raw_thermal_note:
        note_items.append(raw_thermal_note)
    raw_notes = report_data.get("notes", [])
    if isinstance(raw_notes, list):
        for n_item in raw_notes:
            txt = str(n_item or "").strip()
            if txt and txt not in note_items:
                note_items.append(txt)
    elif isinstance(raw_notes, str) and raw_notes.strip() and raw_notes.strip() not in note_items:
        note_items.append(raw_notes.strip())
    if diagnostics.get("diagnostics_status") == "THERMAL_CRITICAL" and not note_items:
        note_items.append(diagnostics.get("diagnostics_summary", ""))
    hw_block = report_data.get("hwtest") if isinstance(report_data.get("hwtest"), dict) else {}
    if _parse_optional_bool(report_data.get("manual_driver_bypass")) is True or _parse_optional_bool(hw_block.get("manual_driver_bypass")) is True:
        bypass_reason = str(
            report_data.get("driver_gate_emergency_override_reason")
            or hw_block.get("driver_gate_emergency_override_reason")
            or ""
        ).strip()
        bypass_note = (
            f"Vanredno otključani testovi (PreAutoDriverGate bypass): {bypass_reason}"
            if bypass_reason
            else "Vanredno otključani testovi (PreAutoDriverGate bypass)"
        )
        if bypass_note not in note_items:
            note_items.append(bypass_note)
    if note_items:
        lines.extend([
            "",
            "### 📝 Napomene za Servis",
            "",
        ])
        for note in note_items:
            lines.append(f"- ⚠️ {note}")

    hw = report_data.get("hw") or {}
    if hw and isinstance(hw, dict):
        lines.extend([
            "",
            "---",
            "",
            "## ⚙️ Hardverski Profil",
            "",
            f"- **Proizvođač:** {hw.get('manufacturer', 'N/A')}",
            f"- **Model:** {hw.get('model', 'N/A')}",
            f"- **Procesor (CPU):** {hw.get('cpu', 'N/A')}",
            f"- **RAM Memorija:** {_format_hw_ram(hw)}",
            f"- **Disk:** {_format_hw_disk(hw)}",
            f"- **Ekran (Display):** {_format_hw_display(hw)}",
        ])

    # Fabrička Garancija (OEM)
    warranty_info = report_data.get("warranty")
    if not warranty_info and isinstance(report_data.get("oem"), dict):
        if "warranty" in report_data["oem"]:
            warranty_info = report_data["oem"]["warranty"]
        elif "status_label" in report_data["oem"]:
            warranty_info = report_data["oem"]

    if "warranty" in report_data or "oem" in report_data:
        w_dict = warranty_info if isinstance(warranty_info, dict) else {}
        status_label = w_dict.get("status_label") or ("U garanciji" if w_dict.get("in_warranty") else ("Nepoznato" if not w_dict else "Istekla garancija"))
        service_level = w_dict.get("service_level") or "N/A"
        start_date = w_dict.get("start_date") or "N/A"
        end_date = w_dict.get("end_date") or "N/A"
        try:
            days_remaining = int(w_dict.get("days_remaining", 0))
        except (ValueError, TypeError):
            days_remaining = 0

        lines.extend([
            "",
            "---",
            "",
            "### 🛡️ Fabrička Garancija (OEM)",
            f"- **Status:** {status_label}",
            f"- **Nivo podrške:** {service_level}",
            f"- **Period:** {start_date} do {end_date} (Preostalo: {days_remaining} dana)",
        ])

    # Hardversko testiranje (WIS.HwTest)
    hwtest = report_data.get("hwtest")
    if hwtest and isinstance(hwtest, dict):
        summary = hwtest.get("summary", {})
        overall = str(summary.get("overall", "UNKNOWN") or "UNKNOWN").strip().upper()
        passed = summary.get("pass", 0)
        failed = summary.get("fail", 0)
        skipped = summary.get("skip", 0)
        na = summary.get("na", 0)

        has_skipped_interactive = _has_skipped_interactive_hwtests(hwtest, report_data=report_data)
        if overall == "FAIL":
            badge = "❌ FAIL"
        elif has_skipped_interactive:
            badge = "⚠️ NEPOTPUNO (preskočeni interaktivni testovi)"
        elif overall in ("PASS", "PASS_WITH_SKIP"):
            badge = "✅ PASS"
        else:
            badge = f"⚪ {overall}"
        lines.extend([
            "",
            "---",
            "",
            "## 🧪 Ručno Hardversko Testiranje (WIS-HwTest)",
            "",
            f"- **Ukupan Ishod:** {badge}",
            f"- **Rezime:** {passed} prošlo, {failed} palo, {skipped} preskočeno, {na} neprimenljivo",
            "",
            "| Test | Ishod | Trajanje | Pokušaji | Detalji / Razlog |",
            "|---|---|---|---|---|"
        ])
        for t in hwtest.get("tests", []):
            tid = t.get("id", "nepoznato")
            tst = str(t.get("status", "N/A") or "N/A").strip().upper()
            ticon = (
                "✅ PASS" if tst == "PASS"
                else ("❌ FAIL" if tst == "FAIL"
                else ("⏭️ SKIP" if tst == "SKIP"
                else ("⏳ PENDING" if tst == "PENDING" else "⚪ N/A")))
            )
            tdur = f"{t.get('duration_s', 0)}s"
            tatt = str(t.get("attempts", 1))
            treason = t.get("reason", "")
            if not treason:
                det = t.get("details", {})
                if isinstance(det, dict) and det:
                    treason = ", ".join(f"{k}: {v}" for k, v in det.items() if v)
            lines.append(f"| `{tid}` | {ticon} | {tdur} | {tatt} | {treason or '—'} |")

    bm = report_data.get("benchmark")
    if isinstance(bm, dict) and bm:
        hit_ratio = bm.get("cache_hit_ratio_pct", 0)
        byte_ratio = bm.get("byte_hit_ratio_pct", 0)
        lan_mbps = bm.get("lan_throughput_mbps", 0)
        wan_mbps = bm.get("wan_throughput_mbps", 0)
        hits = bm.get("cache_hits", 0)
        misses = bm.get("cache_misses", 0)
        lan_mb = round((bm.get("lan_bytes", 0) or 0) / (1024 * 1024), 2)
        wan_mb = round((bm.get("wan_bytes", 0) or 0) / (1024 * 1024), 2)
        lines.extend([
            "",
            "---",
            "",
            "## ⏱️ WIS Benchmark & Performanse",
            "",
            f"- **Cache Hit Ratio:** {hit_ratio}% ({hits} LAN pogodaka / {misses} WAN promašaja)",
            f"- **Byte Hit Ratio:** {byte_ratio}% (LAN: {lan_mb} MB | WAN: {wan_mb} MB)",
            f"- **Protok Mreže (Throughput):** LAN {lan_mbps} Mbps | WAN {wan_mbps} Mbps",
        ])
        phase_durs = bm.get("phase_durations_sec")
        if isinstance(phase_durs, dict) and phase_durs:
            lines.extend([
                "",
                "| Faza | Trajanje |",
                "| :--- | :--- |",
            ])
            for pk in ("Phase1", "Phase2", "Phase3", "Phase4", "Phase5", "Phase6"):
                if pk in phase_durs:
                    lines.append(f"| `{pk}` | {phase_durs.get(pk, 0)}s |")

    lines.extend([
        "",
        "---",
        "*Dokument automatski generisan od strane ServisHub sistema.*",
        ""
    ])

    return "\n".join(lines)


def save_device_report(
    device_id: str,
    payload: dict,
    reports_dir: str,
    dedup_window_sec: int = 1800,
    out_merged: dict = None,
) -> tuple[str, str, str, str]:
    """
    Arhivira JSON i Markdown servisni karton na disk.
    Ako unutar `dedup_window_sec` (podrazumevano 30 min) već postoji izveštaj
    za isti `clean_id` ili isti `serial_number` / `previous_hostname`
    (uz kompatibilan `session_id`/`run_id`), spaja i ažurira postojeći izveštaj
    umesto pravljenja duplih fajlova, čuvajući potvrđene app/hw podatke (IMP-72, IMP-94).
    Parcijalni HwTest payload iz Faze 5 (is_partial_hwtest=True / report_stage='phase5_hwtest')
    nikada ne kreira novi niti gazi postojeći karton na disku (IMP-94b).
    Vraća (json_filepath, md_filepath, json_filename, md_filename).
    """
    import json as _rep_json
    import time as _rep_time

    os.makedirs(reports_dir, exist_ok=True)
    cleanup_stale_tmp_files(reports_dir, max_age_sec=3600.0)
    clean_id = sanitize_id(device_id)
    now_ts = _rep_time.time()

    def _extract_sn(rec: dict) -> str:
        if not isinstance(rec, dict):
            return ""
        hw = rec.get("hw") if isinstance(rec.get("hw"), dict) else (rec.get("hardware") if isinstance(rec.get("hardware"), dict) else {})
        raw_sn = str(rec.get("serial_number") or rec.get("serial") or hw.get("serial") or hw.get("serial_number") or "").strip()
        if raw_sn.lower() in ("", "unknown", "none", "n/a", "to be filled by o.e.m.", "default string"):
            return ""
        return raw_sn.lower()

    def _extract_sid(rec: dict) -> str:
        if not isinstance(rec, dict):
            return ""
        return str(rec.get("install_session_id") or rec.get("session_id") or rec.get("run_id") or "").strip()

    in_sn = _extract_sn(payload)
    in_sid = _extract_sid(payload)
    in_prev_host = str(payload.get("previous_hostname") or "").strip() if isinstance(payload, dict) else ""
    in_prev_clean = sanitize_id(in_prev_host).lower() if in_prev_host and in_prev_host.lower() not in ("unknown", "none", "n/a") else ""
    in_comp_name = str(payload.get("computer_name") or "").strip() if isinstance(payload, dict) else ""
    in_comp_clean = sanitize_id(in_comp_name).lower() if in_comp_name and in_comp_name.lower() not in ("unknown", "none", "n/a") else ""

    reuse_json_filename = None
    reuse_md_filename = None
    matched_old_data = None
    real_reports_dir = os.path.realpath(reports_dir)

    if dedup_window_sec and dedup_window_sec > 0:
        suffix = f"_{clean_id}.json"
        candidates = []
        try:
            for fn in os.listdir(reports_dir):
                if not fn.lower().endswith(".json") or fn.lower().endswith(".tmp"):
                    continue
                fp = os.path.join(reports_dir, fn)
                if os.path.islink(fp) or not os.path.isfile(fp):
                    continue
                try:
                    if os.path.commonpath([real_reports_dir, os.path.realpath(fp)]) != real_reports_dir:
                        continue
                    mtime = os.path.getmtime(fp)
                except (OSError, ValueError):
                    continue
                if (now_ts - mtime) <= dedup_window_sec:
                    exact_prio = 1 if fn.endswith(suffix) else 0
                    candidates.append((exact_prio, mtime, fn, fp))
        except OSError:
            candidates = []

        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        for _, _, cand_fn, cand_fp in candidates:
            try:
                with open(cand_fp, "r", encoding="utf-8") as f:
                    old_data = _rep_json.load(f)
            except Exception:
                continue
            if not isinstance(old_data, dict):
                continue
            old_sn = _extract_sn(old_data)
            old_sid = _extract_sid(old_data)
            if in_sn and old_sn and in_sn != old_sn:
                continue
            if in_sid and old_sid and in_sid != old_sid:
                continue

            old_dev_clean = sanitize_id(str(old_data.get("device_id") or "")).lower()
            old_comp_clean = sanitize_id(str(old_data.get("computer_name") or "")).lower()
            old_prev_clean = sanitize_id(str(old_data.get("previous_hostname") or "")).lower()
            fn_lower = cand_fn.lower()

            id_match = cand_fn.endswith(suffix) or (clean_id.lower() in (old_dev_clean, old_comp_clean))
            sn_match = bool(in_sn and old_sn and in_sn == old_sn)
            prev_match = bool(
                in_prev_clean and (
                    in_prev_clean in (old_dev_clean, old_comp_clean, old_prev_clean)
                    or fn_lower.endswith(f"_{in_prev_clean}.json")
                )
            )
            rev_prev_match = bool(
                old_prev_clean and in_comp_clean and old_prev_clean == in_comp_clean
            )

            if id_match or sn_match or prev_match or rev_prev_match:
                reuse_json_filename = cand_fn
                reuse_md_filename = cand_fn[:-5] + ".md"
                matched_old_data = old_data
                break

    if is_partial_hwtest_payload(payload):
        if reuse_json_filename and reuse_md_filename:
            return (
                os.path.join(reports_dir, reuse_json_filename),
                os.path.join(reports_dir, reuse_md_filename),
                reuse_json_filename,
                reuse_md_filename,
            )
        return None, None, None, None

    promoted_from_old = None
    if reuse_json_filename and reuse_md_filename:
        old_was_tk = "_TK-" in reuse_json_filename.upper()
        new_is_tk = clean_id.upper().startswith("TK-")
        if new_is_tk and not old_was_tk:
            date_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            json_filename = f"{date_str}_{clean_id}.json"
            md_filename = f"{date_str}_{clean_id}.md"
            seq = 1
            while os.path.exists(os.path.join(reports_dir, json_filename)):
                json_filename = f"{date_str}_{seq}_{clean_id}.json"
                md_filename = f"{date_str}_{seq}_{clean_id}.md"
                seq += 1
            promoted_from_old = (
                os.path.join(reports_dir, reuse_json_filename),
                os.path.join(reports_dir, reuse_md_filename),
            )
        else:
            json_filename = reuse_json_filename
            md_filename = reuse_md_filename
    else:
        date_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        json_filename = f"{date_str}_{clean_id}.json"
        md_filename = f"{date_str}_{clean_id}.md"
        seq = 1
        while os.path.exists(os.path.join(reports_dir, json_filename)):
            json_filename = f"{date_str}_{seq}_{clean_id}.json"
            md_filename = f"{date_str}_{seq}_{clean_id}.md"
            seq += 1

    json_filepath = os.path.join(reports_dir, json_filename)
    md_filepath = os.path.join(reports_dir, md_filename)

    sanitized_payload = _sanitize_report_license_fields(payload)
    if isinstance(sanitized_payload.get("hw"), dict):
        if not sanitized_payload["hw"].get("display") and sanitized_payload.get("display"):
            sanitized_payload["hw"]["display"] = sanitized_payload["display"]
    elif sanitized_payload.get("display"):
        sanitized_payload["hw"] = {"display": sanitized_payload["display"]}

    if isinstance(matched_old_data, dict) and matched_old_data:
        sanitized_payload = merge_report_payloads(matched_old_data, sanitized_payload)

    # IMP-112: Kanonski image_type ("preinstalled" | "lean", default "lean") i wim_version
    img_type, wim_ver, _ = extract_image_profile(sanitized_payload)
    sanitized_payload["image_type"] = img_type
    if wim_ver != "unknown" or "wim_version" in sanitized_payload:
        sanitized_payload["wim_version"] = wim_ver

    # IMP-114: Normalizuj kanonski autopilot objekat ako postoji
    if isinstance(sanitized_payload.get("autopilot"), dict) and sanitized_payload["autopilot"]:
        if has_canonical_autopilot_fields(sanitized_payload["autopilot"]) or _ap_clean_str(sanitized_payload["autopilot"].get("status"), 64).upper() in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT"):
            sanitized_payload["autopilot"] = normalize_autopilot_payload(sanitized_payload["autopilot"], default_source="report")

    if isinstance(sanitized_payload.get("errors"), list) and sanitized_payload["errors"]:
        sanitized_payload["errors"] = _filter_stale_session_errors(
            sanitized_payload, {}, sanitized_payload["errors"]
        )
    elif isinstance(sanitized_payload.get("errors"), str) and sanitized_payload["errors"].strip():
        filtered_errs = _filter_stale_session_errors(
            sanitized_payload, {}, [sanitized_payload["errors"]]
        )
        sanitized_payload["errors"] = filtered_errs[0] if filtered_errs else ""

    _atomic_write_json(json_filepath, sanitized_payload)

    md_content = generate_markdown_report(sanitized_payload)
    _atomic_write_text(md_filepath, md_content)

    if isinstance(out_merged, dict):
        out_merged.clear()
        out_merged.update(sanitized_payload)

    if promoted_from_old:
        for old_fp in promoted_from_old:
            try:
                if (
                    old_fp
                    and old_fp not in (json_filepath, md_filepath)
                    and not os.path.islink(old_fp)
                    and os.path.isfile(old_fp)
                    and os.path.commonpath([real_reports_dir, os.path.realpath(old_fp)]) == real_reports_dir
                ):
                    os.remove(old_fp)
            except (OSError, ValueError):
                pass

    return json_filepath, md_filepath, json_filename, md_filename


_HISTORY_PLACEHOLDERS = frozenset({
    "", "n/a", "na", "unknown", "unknown-pc", "none", "null",
    "to be filled by o.e.m.", "default string", "system product name",
    "genericpc", "nepoznato", "nepoznat model", "nepoznat serijski",
})


def _is_valid_history_id(val) -> bool:
    if val is None or isinstance(val, bool):
        return False
    return str(val).strip().lower() not in _HISTORY_PLACEHOLDERS


def _parse_history_ts_and_iso(raw_ts, fname: str = "", fpath: str = "") -> tuple[float, str]:
    if raw_ts is not None and not isinstance(raw_ts, bool):
        if isinstance(raw_ts, (int, float)):
            ts = float(raw_ts)
            try:
                return ts, datetime.fromtimestamp(ts).isoformat()
            except Exception:
                return ts, str(raw_ts)
        if isinstance(raw_ts, str):
            txt = raw_ts.strip()
            if txt:
                try:
                    dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
                    return dt.timestamp(), txt
                except Exception:
                    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d_%H%M%S", "%Y-%m-%dT%H:%M:%S"):
                        try:
                            dt = datetime.strptime(txt, fmt)
                            return dt.timestamp(), txt
                        except ValueError:
                            pass
    if fname:
        m = re.search(r"(\d{8}_\d{6})", fname)
        if m:
            try:
                dt = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
                return dt.timestamp(), dt.isoformat()
            except ValueError:
                pass
    if fpath and os.path.isfile(fpath):
        try:
            mt = os.path.getmtime(fpath)
            return mt, datetime.fromtimestamp(mt).isoformat()
        except OSError:
            pass
    return 0.0, ""


def _safe_wis_intervention_summary(report_data: dict) -> str:
    """Generiše čitak sažetak WIS kartona bez izlaganja servisnih tajni ili ključeva."""
    handover = compute_handover_status(report_data)
    parts = [f"WIS instalacija ({handover})"]

    dur_sec = report_data.get("duration_seconds", 0)
    try:
        dur_sec_int = int(float(dur_sec or 0))
    except (ValueError, TypeError):
        dur_sec_int = 0
    dur_fmt = str(report_data.get("duration_formatted") or "").strip()
    if dur_fmt and dur_fmt != "N/A":
        parts.append(f"Trajanje: {dur_fmt}")
    elif dur_sec_int > 0:
        parts.append(f"Trajanje: {dur_sec_int // 60}m {dur_sec_int % 60:02d}s")

    apps = report_data.get("apps")
    if isinstance(apps, dict) and apps:
        ok_cnt = sum(1 for v in apps.values() if str(v).strip().upper() in ("OK", "COMPLETED", "SUCCESS", "TRUE"))
        parts.append(f"Aplikacije: {ok_cnt}/{len(apps)}")

    hwtest = report_data.get("hwtest")
    if isinstance(hwtest, dict):
        overall = str((hwtest.get("summary") or {}).get("overall") or "").strip()
        if overall:
            parts.append(f"HwTest: {overall}")

    diag = diagnostics_contract(report_data)
    if diag.get("diagnostics_status") and diag["diagnostics_status"] != "NOT_VERIFIED":
        parts.append(f"Hlađenje: {diag['diagnostics_status']}")

    lic = _extract_license_summary(report_data)
    if lic:
        parts.append(f"Win: {'OK' if lic.get('windows_activated') else 'N/A'} / Office: {lic.get('office_status_label')}")

    return _mask_license_keys(" • ".join(parts))


def get_device_history(clean_id: str, reports_dir: str = None, serial_hint: str = None) -> dict:
    """
    Očitava istoriju intervencija i servisni dnevnik za dati uređaj.
    Proverava postojanje AGY foldera storage/reports/<clean_id>/ (ili DEVICE_INFO.json)
    kao i kanonskih WIS JSON kartona u korenu reports_dir (*.json).
    Vraća sortirano najnovije prvo.
    """
    from servishub.config import active_config
    base_dir = reports_dir or active_config.reports_dir
    raw_clean = str(clean_id or "").strip()
    sanitized = sanitize_id(raw_clean)

    empty_resp = {
        "status": "ok",
        "is_registered": False,
        "device_tag": sanitized,
        "serial_number": "",
        "manufacturer": "",
        "model": "",
        "first_seen": None,
        "last_seen": None,
        "total_interventions": 0,
        "interventions": [],
        "dnevnik_markdown": "",
        "warranty": None,
        "oem": None,
    }

    if not base_dir or not os.path.isdir(base_dir) or not raw_clean or sanitized in ("", "UNKNOWN"):
        return empty_resp

    real_base = os.path.realpath(base_dir)
    hint_clean = str(serial_hint or "").strip()
    hint_san = sanitize_id(hint_clean) if hint_clean else ""

    def _is_safe_subpath(target_path: str) -> bool:
        try:
            if os.path.islink(target_path):
                return False
            return os.path.commonpath([real_base, os.path.realpath(target_path)]) == real_base
        except (ValueError, OSError):
            return False

    # 1. Pronađi AGY poddirektorijum (tačan tag, DEVICE_INFO.json SN ili substring taga)
    dev_dir = os.path.join(base_dir, sanitized)
    if not (_is_safe_subpath(dev_dir) and os.path.isdir(dev_dir)):
        dev_dir = ""
        sn_match_dir = None
        sub_match_dir = None
        lookup_norms = {sanitized.lower(), raw_clean.lower()}
        if hint_clean:
            lookup_norms.add(hint_clean.lower())
            lookup_norms.add(hint_san.lower())
        try:
            with os.scandir(base_dir) as it:
                for entry in sorted(it, key=lambda e: e.name):
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    candidate = entry.path
                    if not _is_safe_subpath(candidate):
                        continue
                    dinfo_file = os.path.join(candidate, "DEVICE_INFO.json")
                    if os.path.isfile(dinfo_file) and _is_safe_subpath(dinfo_file):
                        try:
                            with open(dinfo_file, "r", encoding="utf-8") as f:
                                dinfo_data = json.load(f)
                            d_sn = str(dinfo_data.get("serial_number", "")).strip()
                            if _is_valid_history_id(d_sn) and (
                                d_sn.lower() in lookup_norms or sanitize_id(d_sn).lower() in lookup_norms
                            ):
                                sn_match_dir = candidate
                                sanitized = entry.name
                                break
                        except Exception:
                            pass
                    if sub_match_dir is None and sanitized.lower() in entry.name.lower():
                        sub_match_dir = (candidate, entry.name)
        except OSError:
            pass
        if sn_match_dir:
            dev_dir = sn_match_dir
        elif sub_match_dir:
            dev_dir, sanitized = sub_match_dir

    device_info = {}
    dnevnik_markdown = ""
    interventions = []

    if dev_dir and os.path.isdir(dev_dir) and _is_safe_subpath(dev_dir):
        dinfo_path = os.path.join(dev_dir, "DEVICE_INFO.json")
        if os.path.isfile(dinfo_path) and _is_safe_subpath(dinfo_path):
            try:
                with open(dinfo_path, "r", encoding="utf-8") as f:
                    device_info = json.load(f)
            except Exception:
                device_info = {}

        dnevnik_path = os.path.join(dev_dir, "SERVISNI_DNEVNIK.md")
        if os.path.isfile(dnevnik_path) and _is_safe_subpath(dnevnik_path):
            try:
                with open(dnevnik_path, "r", encoding="utf-8") as f:
                    dnevnik_markdown = f.read()
            except Exception:
                dnevnik_markdown = ""

        sessions_dir = os.path.join(dev_dir, "sessions")
        if os.path.isdir(sessions_dir) and _is_safe_subpath(sessions_dir):
            session_files = sorted(f for f in os.listdir(sessions_dir) if f.endswith(".json"))
            for sf in session_files:
                sf_path = os.path.join(sessions_dir, sf)
                if not _is_safe_subpath(sf_path) or not os.path.isfile(sf_path):
                    continue
                try:
                    with open(sf_path, "r", encoding="utf-8") as f:
                        sess_data = json.load(f)
                    raw_dt = sess_data.get("timestamp") or sess_data.get("date", "")
                    ts_score, iso_dt = _parse_history_ts_and_iso(raw_dt, sf, sf_path)
                    interventions.append({
                        "date": raw_dt or iso_dt,
                        "session_id": sess_data.get("session_id", ""),
                        "summary": _mask_license_keys(sess_data.get("summary", "")),
                        "status": sess_data.get("status", "COMPLETED"),
                        "tools_used": sess_data.get("tools_executed") or sess_data.get("tools_used") or [],
                        "serviser_id": sess_data.get("serviser_id", ""),
                        "_sort_ts": ts_score,
                    })
                except Exception:
                    continue

        if not interventions and dnevnik_markdown:
            pattern = r"###\s+\[Datum:\s*([^\]]+)\]\s*(?:-\s*(.*))?"
            matches = list(re.finditer(pattern, dnevnik_markdown))
            for i, match in enumerate(matches):
                dt_str = match.group(1).strip()
                title_str = (match.group(2) or "").strip()
                start_pos = match.end()
                end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(dnevnik_markdown)
                section_text = dnevnik_markdown[start_pos:end_pos].strip()

                summary_line = title_str
                if section_text:
                    first_line = section_text.splitlines()[0].strip().lstrip("-* ")
                    summary_line = f"{summary_line}: {first_line}" if summary_line else first_line

                ts_score, _ = _parse_history_ts_and_iso(dt_str)
                interventions.append({
                    "date": dt_str,
                    "session_id": "",
                    "summary": summary_line or "Intervencija zabeležena u dnevniku",
                    "status": "COMPLETED",
                    "tools_used": [],
                    "_sort_ts": ts_score,
                })

    # 2. Proširi pretragu na kanonske WIS JSON kartone u korenu reports_dir
    target_norms = set()
    for seed in (
        raw_clean,
        sanitized,
        hint_clean,
        hint_san,
        device_info.get("serial_number") if isinstance(device_info, dict) else "",
        device_info.get("device_tag") if isinstance(device_info, dict) else "",
        (device_info.get("hardware") or {}).get("serial_number") if isinstance(device_info, dict) and isinstance(device_info.get("hardware"), dict) else "",
    ):
        if _is_valid_history_id(seed):
            s_val = str(seed).strip()
            target_norms.add(s_val.lower())
            target_norms.add(sanitize_id(s_val).lower())

    wis_records: list[tuple[float, dict, str, dict]] = []
    seen_wis_sids: dict[str, int] = {}

    try:
        with os.scandir(base_dir) as it:
            root_entries = sorted(it, key=lambda e: e.name)
    except OSError:
        root_entries = []

    for entry in root_entries:
        fname = entry.name
        if not fname.lower().endswith(".json") or fname.lower().endswith(".tmp"):
            continue
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            continue
        fpath = entry.path
        if not _is_safe_subpath(fpath):
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        hw = data.get("hw") if isinstance(data.get("hw"), dict) else (data.get("hardware") if isinstance(data.get("hardware"), dict) else {})
        candidates = (
            data.get("serial_number"),
            data.get("serial"),
            hw.get("serial"),
            hw.get("serial_number"),
            data.get("device_id"),
            data.get("computer_name"),
            data.get("device_tag"),
        )
        matched = False
        for cand in candidates:
            if not _is_valid_history_id(cand):
                continue
            c_str = str(cand).strip()
            if c_str.lower() in target_norms or sanitize_id(c_str).lower() in target_norms:
                matched = True
                break
        if not matched:
            low_fn = fname.lower()
            for tn in target_norms:
                if tn and (low_fn.startswith(f"report_{tn}_") or low_fn.endswith(f"_{tn}.json")):
                    matched = True
                    break
        if not matched:
            continue

        safe_data = _sanitize_report_license_fields(data)
        raw_ts = safe_data.get("timestamp") or safe_data.get("completed_at") or safe_data.get("last_seen")
        ts_score, iso_dt = _parse_history_ts_and_iso(raw_ts, fname, fpath)

        dur_sec = safe_data.get("duration_seconds", 0)
        try:
            dur_sec_int = int(float(dur_sec or 0))
        except (ValueError, TypeError):
            dur_sec_int = 0
        dur_fmt = str(safe_data.get("duration_formatted") or "").strip()
        if (not dur_fmt or dur_fmt == "N/A") and dur_sec_int > 0:
            dur_fmt = f"{dur_sec_int // 60}m {dur_sec_int % 60:02d}s"

        handover_st = compute_handover_status(safe_data)
        tools_used = ["WIS Deploy"]
        if isinstance(safe_data.get("hwtest"), dict) and safe_data["hwtest"]:
            tools_used.append("WIS-HwTest")

        sid = str(safe_data.get("session_id") or safe_data.get("run_id") or "").strip()
        wis_item = {
            "date": iso_dt,
            "session_id": sid,
            "summary": _safe_wis_intervention_summary(safe_data),
            "status": str(safe_data.get("status") or "COMPLETED"),
            "handover_status": handover_st,
            "duration_seconds": dur_sec_int,
            "duration_formatted": dur_fmt or "N/A",
            "report_file": fname,
            "tools_used": tools_used,
            "serviser_id": str(safe_data.get("serviser_id") or "WIS"),
            "_sort_ts": ts_score,
        }

        if sid and sid in seen_wis_sids:
            prev_idx = seen_wis_sids[sid]
            if ts_score >= wis_records[prev_idx][0]:
                wis_records[prev_idx] = (ts_score, safe_data, fname, wis_item)
        else:
            if sid:
                seen_wis_sids[sid] = len(wis_records)
            wis_records.append((ts_score, safe_data, fname, wis_item))

    for _, _, _, w_item in wis_records:
        interventions.append(w_item)

    if not interventions and not dnevnik_markdown and not device_info and not wis_records:
        return empty_resp

    # Sortiraj sve intervencije najnovije prvo
    interventions.sort(key=lambda x: (float(x.get("_sort_ts") or 0.0), str(x.get("date") or "")), reverse=True)

    date_pairs = [
        (float(item.get("_sort_ts") or 0.0), item["date"])
        for item in interventions
        if item.get("date")
    ]
    for item in interventions:
        item.pop("_sort_ts", None)

    wis_sorted = sorted(wis_records, key=lambda x: x[0], reverse=True)
    latest_wis = wis_sorted[0][1] if wis_sorted else {}
    latest_wis_hw = (
        latest_wis.get("hw")
        if isinstance(latest_wis.get("hw"), dict)
        else (latest_wis.get("hardware") if isinstance(latest_wis.get("hardware"), dict) else {})
    )

    hw = device_info.get("hardware") if isinstance(device_info.get("hardware"), dict) else {}

    def _pick_first_valid(*vals) -> str:
        for v in vals:
            if _is_valid_history_id(v):
                return str(v).strip()
        return ""

    serial = _pick_first_valid(
        device_info.get("serial_number"),
        hw.get("serial_number"),
        hw.get("serial"),
        latest_wis.get("serial_number"),
        latest_wis.get("serial"),
        latest_wis_hw.get("serial"),
        latest_wis_hw.get("serial_number"),
        hint_clean,
    )
    manufacturer = _pick_first_valid(
        device_info.get("manufacturer"),
        hw.get("manufacturer"),
        latest_wis_hw.get("manufacturer"),
        latest_wis.get("manufacturer"),
    )
    model = _pick_first_valid(
        device_info.get("model"),
        hw.get("model"),
        latest_wis_hw.get("model"),
        latest_wis.get("device_model"),
        latest_wis.get("model"),
    )

    if dev_dir:
        resolved_tag = os.path.basename(dev_dir)
    else:
        resolved_tag = _pick_first_valid(
            latest_wis.get("device_tag"),
            latest_wis.get("device_id"),
            latest_wis.get("computer_name"),
            sanitized,
        ) or sanitized
        resolved_tag = sanitize_id(resolved_tag)

    all_date_candidates: list[tuple[float, str]] = list(date_pairs)
    for d_key in ("first_seen", "last_seen"):
        d_val = device_info.get(d_key)
        if d_val:
            d_ts, d_iso = _parse_history_ts_and_iso(d_val)
            all_date_candidates.append((d_ts, str(d_val)))

    if all_date_candidates:
        all_date_candidates.sort(key=lambda x: (x[0], x[1]))
        first_seen = device_info.get("first_seen") or all_date_candidates[0][1]
        if all_date_candidates[0][0] > 0 and device_info.get("first_seen"):
            fs_ts, _ = _parse_history_ts_and_iso(device_info["first_seen"])
            if fs_ts > 0 and all_date_candidates[0][0] < fs_ts:
                first_seen = all_date_candidates[0][1]
        last_seen = device_info.get("last_seen") or all_date_candidates[-1][1]
        if all_date_candidates[-1][0] > 0 and device_info.get("last_seen"):
            ls_ts, _ = _parse_history_ts_and_iso(device_info["last_seen"])
            if ls_ts > 0 and all_date_candidates[-1][0] > ls_ts:
                last_seen = all_date_candidates[-1][1]
    else:
        first_seen = device_info.get("first_seen")
        last_seen = device_info.get("last_seen")

    warranty = device_info.get("warranty") if isinstance(device_info.get("warranty"), dict) else latest_wis.get("warranty")
    oem = device_info.get("oem") if isinstance(device_info.get("oem"), dict) else latest_wis.get("oem")

    return {
        "status": "ok",
        "is_registered": True,
        "device_tag": resolved_tag,
        "serial_number": serial,
        "manufacturer": manufacturer,
        "model": model,
        "first_seen": first_seen,
        "last_seen": last_seen,
        "total_interventions": len(interventions),
        "interventions": interventions,
        "dnevnik_markdown": dnevnik_markdown,
        "warranty": warranty,
        "oem": oem,
    }


def save_agy_session(clean_id: str, payload: dict, reports_dir: str = None) -> dict:
    """
    Arhivira AGY servisnu sesiju na disk.
    Kreira/ažurira:
    - sessions/<timestamp_slug>_<session_id>.json
    - SERVISNI_DNEVNIK.md
    - DEVICE_INFO.json (ako payload sadrži 'hardware' ili 'serial_number')
    - latest_report.md (ako payload sadrži 'report_markdown')
    Vraća rečnik sa putanjama kreiranih/ažuriranih fajlova.
    """
    from servishub.config import active_config
    base_dir = reports_dir or active_config.reports_dir
    sanitized = sanitize_id(clean_id)

    dev_dir = os.path.join(base_dir, sanitized)
    sessions_dir = os.path.join(dev_dir, "sessions")
    os.makedirs(sessions_dir, exist_ok=True)

    session_id = payload.get("session_id")
    if not session_id:
        import uuid
        session_id = str(uuid.uuid4())
        payload["session_id"] = session_id

    safe_sess_id = sanitize_id(str(session_id))
    ts_raw = payload.get("timestamp")
    if ts_raw and isinstance(ts_raw, str):
        clean_ts = sanitize_id(ts_raw.replace("T", "_").replace("Z", "").replace(":", ""))
        ts_slug = clean_ts[:17]
    else:
        ts_slug = datetime.now().strftime("%Y-%m-%d_%H%M%S")

    session_filename = f"{ts_slug}_{safe_sess_id}.json"
    session_filepath = os.path.join(sessions_dir, session_filename)
    _atomic_write_json(session_filepath, payload)

    dnevnik_path = os.path.join(dev_dir, "SERVISNI_DNEVNIK.md")
    dnevnik_entry = payload.get("dnevnik_entry")
    if not dnevnik_entry:
        summary = payload.get("summary", "Dijagnostička sesija")
        status = payload.get("status", "COMPLETED")
        ts_str = payload.get("timestamp") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        dnevnik_entry = f"### [Datum: {ts_str}] - Status: {status}\n- **Sažetak:** {summary}"
    dnevnik_entry = str(dnevnik_entry).strip()

    if not os.path.isfile(dnevnik_path):
        header = (
            f"# Servisni Dnevnik Intervencija: {sanitized}\n\n"
            "Ovaj dokument sadrzi istoriju svih servisnih intervencija i dijagnostickih nalaza za ovaj racunar.\n\n"
            "---\n\n"
        )
        with open(dnevnik_path, "w", encoding="utf-8") as f:
            f.write(header + dnevnik_entry + "\n")
    else:
        with open(dnevnik_path, "a", encoding="utf-8") as f:
            f.write(f"\n\n{dnevnik_entry}\n")

    hw = payload.get("hardware")
    dev_info_path = os.path.join(dev_dir, "DEVICE_INFO.json")
    dev_info_created = False
    if hw or payload.get("serial_number") or payload.get("warranty") or payload.get("oem"):
        dev_info = {}
        if os.path.isfile(dev_info_path):
            try:
                with open(dev_info_path, "r", encoding="utf-8") as f:
                    dev_info = json.load(f)
            except Exception:
                dev_info = {}

        dev_info["device_tag"] = sanitized
        if payload.get("serial_number"):
            dev_info["serial_number"] = payload["serial_number"]
        elif isinstance(hw, dict) and hw.get("serial_number"):
            dev_info["serial_number"] = hw["serial_number"]

        if isinstance(hw, dict):
            if hw.get("manufacturer"):
                dev_info["manufacturer"] = hw["manufacturer"]
            if hw.get("model"):
                dev_info["model"] = hw["model"]
            dev_info["hardware"] = hw

        if payload.get("warranty"):
            dev_info["warranty"] = payload["warranty"]
        elif isinstance(payload.get("oem"), dict) and "warranty" in payload.get("oem"):
            dev_info["warranty"] = payload["oem"]["warranty"]
        elif isinstance(payload.get("oem"), dict) and "status_label" in payload.get("oem"):
            dev_info["warranty"] = payload["oem"]

        if payload.get("oem"):
            dev_info["oem"] = payload["oem"]

        now_iso = payload.get("timestamp") or datetime.now().isoformat()
        if "first_seen" not in dev_info:
            dev_info["first_seen"] = now_iso
        dev_info["last_seen"] = now_iso

        _atomic_write_json(dev_info_path, dev_info)
        dev_info_created = True

    report_md = payload.get("report_markdown")
    latest_report_path = os.path.join(dev_dir, "latest_report.md")
    latest_report_created = False
    if report_md:
        _atomic_write_text(latest_report_path, str(report_md))
        latest_report_created = True

    return {
        "session_file": session_filepath,
        "session_filename": session_filename,
        "dnevnik_file": dnevnik_path,
        "device_info_file": dev_info_path if dev_info_created else None,
        "latest_report_file": latest_report_path if latest_report_created else None,
    }


def register_new_device(clean_id: str, payload: dict, reports_dir: str = None) -> dict:
    """
    Kreira novi karton računara na Servis Hub-u pre početka dijagnostike (Pre-flight registracija).
    Kreira/ažurira:
    - DEVICE_INFO.json sa statusom 'U_DIJAGNOSTICI' i hardverskim profilom
    - SERVISNI_DNEVNIK.md (inicijalni prijem)
    """
    from servishub.config import active_config
    base_dir = reports_dir or active_config.reports_dir
    sanitized = sanitize_id(clean_id)

    dev_dir = os.path.join(base_dir, sanitized)
    sessions_dir = os.path.join(dev_dir, "sessions")
    os.makedirs(sessions_dir, exist_ok=True)

    dev_info_path = os.path.join(dev_dir, "DEVICE_INFO.json")
    is_new = not os.path.isfile(dev_info_path)
    dev_info = {}
    if not is_new:
        try:
            with open(dev_info_path, "r", encoding="utf-8") as f:
                dev_info = json.load(f)
        except Exception:
            dev_info = {}

    hw = payload.get("hardware") or {}
    serial = payload.get("serial_number") or hw.get("serial_number") or dev_info.get("serial_number") or ""
    manufacturer = payload.get("manufacturer") or hw.get("manufacturer") or dev_info.get("manufacturer") or "Generic"
    model = payload.get("model") or hw.get("model") or dev_info.get("model") or "System"
    status = payload.get("status", "U_DIJAGNOSTICI")
    serviser = payload.get("serviser_id", "USB_TEREN_01")
    now_iso = payload.get("timestamp") or datetime.now().isoformat()

    dev_info["device_tag"] = sanitized
    dev_info["serial_number"] = serial
    dev_info["manufacturer"] = manufacturer
    dev_info["model"] = model
    dev_info["hardware"] = hw if hw else dev_info.get("hardware", {})
    dev_info["status"] = status
    dev_info["serviser_id"] = serviser
    if "first_seen" not in dev_info:
        dev_info["first_seen"] = now_iso
    dev_info["last_seen"] = now_iso

    _atomic_write_json(dev_info_path, dev_info)

    dnevnik_path = os.path.join(dev_dir, "SERVISNI_DNEVNIK.md")
    ts_str = payload.get("timestamp") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    prijem_entry = (
        f"### [Datum: {ts_str}] - Status: {status}\n"
        f"- **Prijem na servis:** Računar primljen na dijagnostiku (Serviser: {serviser}).\n"
        f"- **Hardver:** {manufacturer} {model} | CPU: {hw.get('cpu', 'N/A')} | RAM: {_format_hw_ram(hw)}"
    )

    if not os.path.isfile(dnevnik_path):
        header = (
            f"# Servisni Dnevnik Intervencija: {sanitized}\n\n"
            "Ovaj dokument sadrzi istoriju svih servisnih intervencija i dijagnostickih nalaza za ovaj racunar.\n\n"
            "---\n\n"
        )
        with open(dnevnik_path, "w", encoding="utf-8") as f:
            f.write(header + prijem_entry + "\n")
    else:
        with open(dnevnik_path, "a", encoding="utf-8") as f:
            f.write(f"\n\n{prijem_entry}\n")

    return {
        "status": "ok",
        "is_registered": True,
        "action": "created" if is_new else "updated",
        "device_tag": sanitized,
        "device_info_file": dev_info_path,
        "dnevnik_file": dnevnik_path,
    }


def save_device_checkpoint(clean_id: str, payload: dict, reports_dir: str = None) -> dict:
    """
    Beleži operativni checkpoint (nalaz) tokom trajanja dijagnostike.
    Ažurira DEVICE_INFO.json i SERVISNI_DNEVNIK.md bez prekidanja sesije.
    """
    from servishub.config import active_config
    base_dir = reports_dir or active_config.reports_dir
    sanitized = sanitize_id(clean_id)

    dev_dir = os.path.join(base_dir, sanitized)
    sessions_dir = os.path.join(dev_dir, "sessions")
    os.makedirs(sessions_dir, exist_ok=True)

    checkpoint_id = payload.get("checkpoint_id")
    if not checkpoint_id:
        import uuid
        checkpoint_id = str(uuid.uuid4())
        payload["checkpoint_id"] = checkpoint_id

    summary = payload.get("summary", "Operativni servisni checkpoint.")
    status = payload.get("status", "U_DIJAGNOSTICI")
    ts_str = payload.get("timestamp") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now_iso = payload.get("timestamp") or datetime.now().isoformat()
    tools = payload.get("tools_executed") or []

    # Ažuriranje DEVICE_INFO.json
    dev_info_path = os.path.join(dev_dir, "DEVICE_INFO.json")
    dev_info = {}
    if os.path.isfile(dev_info_path):
        try:
            with open(dev_info_path, "r", encoding="utf-8") as f:
                dev_info = json.load(f)
        except Exception:
            dev_info = {}

    dev_info["device_tag"] = sanitized
    dev_info["status"] = status
    dev_info["last_seen"] = now_iso
    _atomic_write_json(dev_info_path, dev_info)

    # Dodavanje u SERVISNI_DNEVNIK.md
    dnevnik_path = os.path.join(dev_dir, "SERVISNI_DNEVNIK.md")
    cp_entry = f"### [Datum: {ts_str}] - Status: {status}\n- **Kontrolna tačka (Checkpoint):** {summary}"
    if tools:
        cp_entry += f"\n- **Pokrenuti alati:** {', '.join(tools)}"

    if not os.path.isfile(dnevnik_path):
        header = (
            f"# Servisni Dnevnik Intervencija: {sanitized}\n\n"
            "Ovaj dokument sadrzi istoriju svih servisnih intervencija i dijagnostickih nalaza za ovaj racunar.\n\n"
            "---\n\n"
        )
        with open(dnevnik_path, "w", encoding="utf-8") as f:
            f.write(header + cp_entry + "\n")
    else:
        with open(dnevnik_path, "a", encoding="utf-8") as f:
            f.write(f"\n\n{cp_entry}\n")

    return {
        "status": "ok",
        "checkpoint_id": checkpoint_id,
        "device_tag": sanitized,
        "status_code": status,
        "dnevnik_file": dnevnik_path,
    }


def _extract_hwtest_summary(hwtest) -> dict | None:
    """Izdvaja sažete brojače (pass/fail/skip/overall) iz hwtest objekta."""
    if not isinstance(hwtest, dict) or not hwtest:
        return None
    summary = hwtest.get("summary") if isinstance(hwtest.get("summary"), dict) else {}

    def _as_int(val):
        if val is None or isinstance(val, bool):
            return 0
        try:
            return max(0, int(val))
        except (ValueError, TypeError):
            return 0

    pass_cnt = _as_int(summary.get("pass") if "pass" in summary else summary.get("passed"))
    fail_cnt = _as_int(summary.get("fail") if "fail" in summary else summary.get("failed"))
    skip_cnt = _as_int(summary.get("skip") if "skip" in summary else summary.get("skipped"))
    overall = str(summary.get("overall") or "").strip().upper()

    tests = hwtest.get("tests")
    if isinstance(tests, list) and tests and (pass_cnt + fail_cnt + skip_cnt == 0):
        for t in tests:
            if not isinstance(t, dict):
                continue
            st = str(t.get("status") or "").strip().upper()
            if st in ("PASS", "PASSED", "OK", "SUCCESS"):
                pass_cnt += 1
            elif st in ("FAIL", "FAILED", "ERROR", "CRITICAL"):
                fail_cnt += 1
            elif st in ("SKIP", "SKIPPED", "PENDING"):
                skip_cnt += 1

    if not overall:
        if fail_cnt > 0 or hwtest.get("passed") is False:
            overall = "FAIL"
        elif skip_cnt > 0 and pass_cnt > 0:
            overall = "PASS_WITH_SKIP"
        elif pass_cnt > 0 or hwtest.get("passed") is True:
            overall = "PASS"
        else:
            overall = "UNKNOWN"

    return {
        "pass": pass_cnt,
        "fail": fail_cnt,
        "skip": skip_cnt,
        "overall": overall,
    }


def _extract_smart_summary(rec: dict, nested: dict) -> dict | None:
    """Izdvaja kanonski SMART sažetak (category i ssd_health) ako postoji."""
    def _pick(key: str):
        val = rec.get(key)
        if val is None and isinstance(nested, dict):
            val = nested.get(key)
        return val

    raw_smart = _pick("smart")
    ssd_pct = _pick("ssd_health_percent")
    ssd_cat = _pick("ssd_health_category")
    if isinstance(raw_smart, dict) and raw_smart:
        cat = str(raw_smart.get("category") or raw_smart.get("status") or ssd_cat or "").strip()
        health = raw_smart.get("ssd_health")
        if health is None:
            health = raw_smart.get("SsdHealth")
        if health is None:
            health = raw_smart.get("health_percent")
        if health is None:
            health = raw_smart.get("percent")
        if health is None and ssd_pct not in (None, ""):
            health = ssd_pct
        if cat or health is not None:
            return {"category": cat or "UNKNOWN", "ssd_health": health}
    if ssd_cat or ssd_pct not in (None, ""):
        return {
            "category": str(ssd_cat or "UNKNOWN").strip(),
            "ssd_health": ssd_pct if ssd_pct not in ("",) else None,
        }
    return None


def _extract_warranty_summary(rec: dict, nested: dict) -> dict | None:
    """Izdvaja warranty objekat iz zapisa ili ugnježdenog oem objekta."""
    for src in (rec, nested):
        if not isinstance(src, dict):
            continue
        w = src.get("warranty")
        if isinstance(w, dict) and w:
            return dict(w)
        oem = src.get("oem")
        if isinstance(oem, dict):
            if isinstance(oem.get("warranty"), dict) and oem["warranty"]:
                return dict(oem["warranty"])
    return None


def _parse_duration_sec_and_fmt(rec: dict, nested: dict) -> tuple[int, str]:
    """Izdvaja trajanje instalacije u sekundama i formatiran string."""
    raw_sec = None
    raw_fmt = ""
    for src in (rec, nested):
        if not isinstance(src, dict):
            continue
        if raw_sec is None:
            for k in ("duration_seconds", "duration_sec", "duration"):
                v = src.get(k)
                if v not in (None, "") and not isinstance(v, bool):
                    raw_sec = v
                    break
        if not raw_fmt:
            fv = str(src.get("duration_formatted") or "").strip()
            if fv and fv.upper() not in ("N/A", "NONE", "NULL"):
                raw_fmt = fv

    if raw_sec is None:
        for src in (rec, nested):
            bm = src.get("benchmark") if isinstance(src, dict) else None
            if isinstance(bm, dict) and bm.get("total_phase_duration_sec") not in (None, ""):
                raw_sec = bm.get("total_phase_duration_sec")
                break

    dur_sec = 0
    if raw_sec is not None:
        if isinstance(raw_sec, (int, float)):
            dur_sec = max(0, int(raw_sec))
        else:
            s = str(raw_sec).strip()
            if s.isdigit():
                dur_sec = int(s)
            else:
                m_hms = re.fullmatch(r"(\d{1,3}):(\d{1,2}):(\d{1,2})", s)
                m_ms = re.fullmatch(r"(\d{1,3}):(\d{1,2})", s)
                if m_hms:
                    dur_sec = int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3))
                elif m_ms:
                    dur_sec = int(m_ms.group(1)) * 60 + int(m_ms.group(2))
                else:
                    matched = False
                    for pat, mult in ((r"(\d+)\s*h", 3600), (r"(\d+)\s*m", 60), (r"(\d+)\s*s", 1)):
                        m_u = re.search(pat, s, re.IGNORECASE)
                        if m_u:
                            dur_sec += int(m_u.group(1)) * mult
                            matched = True
                    if not matched:
                        try:
                            dur_sec = max(0, int(float(s)))
                        except (ValueError, TypeError):
                            dur_sec = 0

    if not raw_fmt and dur_sec > 0:
        if dur_sec >= 3600:
            raw_fmt = f"{dur_sec // 3600}h {(dur_sec % 3600) // 60}m {dur_sec % 60:02d}s"
        else:
            raw_fmt = f"{dur_sec // 60}m {dur_sec % 60:02d}s"
    return dur_sec, raw_fmt or "—"


def _is_autopilot_flagged(ap_obj) -> bool:
    if not isinstance(ap_obj, dict) or not ap_obj:
        return False
    if ap_obj.get("is_locked") is True or ap_obj.get("is_registered") is True:
        return True
    if str(ap_obj.get("binary_verdict") or "").strip().upper() == "IMA_AUTOPILOT":
        return True
    if str(ap_obj.get("status") or "").strip().upper() in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT"):
        return True
    return False


def list_archived_reports(
    reports_dir: str,
    fleet_devices: dict = None,
    query: str = "",
    status_filter: str = "",
    limit: int = 200,
) -> dict:
    """
    Bezbedno skenira `reports_dir` (*.json kartone sortirano po vremenu izmene opadajuće,
    ignorišući nevalidan JSON/IO greške i symlinkove) i spaja ih sa aktivnim `fleet_devices`
    iz memorije bez duplikata po normalizovanom `serial` ili `device_id`.
    """
    try:
        eff_limit = max(1, min(1000, int(limit)))
    except (ValueError, TypeError):
        eff_limit = 200

    q_norm = str(query or "").strip().lower()
    sf_norm = str(status_filter or "").strip().lower()
    if sf_norm == "all":
        sf_norm = ""

    def _clean_ident(val) -> str:
        if val is None or isinstance(val, bool):
            return ""
        s = str(val).strip()
        if not s or _is_empty_or_placeholder_report_hw_val(s):
            return ""
        return s

    def _extract_meta(rec: dict, fallback_id: str = "") -> tuple[str, str, str, str, str]:
        nested = rec.get("latest_report") if isinstance(rec.get("latest_report"), dict) else {}
        hw = {}
        for src in (nested, rec):
            for hk in ("hw", "hardware"):
                if isinstance(src.get(hk), dict):
                    hw.update({k: v for k, v in src[hk].items() if v not in (None, "")})
        comp_name = (
            _clean_ident(rec.get("computer_name"))
            or _clean_ident(nested.get("computer_name"))
            or _clean_ident(rec.get("device_tag"))
            or _clean_ident(fallback_id)
        )
        dev_id = (
            _clean_ident(rec.get("device_id"))
            or _clean_ident(nested.get("device_id"))
            or comp_name
            or _clean_ident(fallback_id)
        )
        serial = ""
        for cand in (
            rec.get("serial_number"),
            rec.get("serial"),
            nested.get("serial_number"),
            nested.get("serial"),
            hw.get("serial_number"),
            hw.get("serial"),
        ):
            c_sn = _clean_ident(cand)
            if c_sn:
                serial = c_sn
                break
        manufacturer = (
            _clean_ident(rec.get("manufacturer"))
            or _clean_ident(nested.get("manufacturer"))
            or _clean_ident(hw.get("manufacturer"))
            or _clean_ident(hw.get("oem"))
        )
        model = (
            _clean_ident(rec.get("model"))
            or _clean_ident(nested.get("model"))
            or _clean_ident(hw.get("model"))
        )
        return dev_id, serial, comp_name or dev_id, manufacturer, model

    def _dedup_keys(dev_id: str, serial: str, comp_name: str) -> list[str]:
        keys = []
        if serial:
            sn_s = sanitize_id(serial).upper()
            if sn_s and sn_s != "UNKNOWN":
                keys.append(f"SN:{sn_s}")
        for cand in (dev_id, comp_name):
            if cand:
                id_s = sanitize_id(cand).upper()
                if id_s and id_s != "UNKNOWN":
                    keys.append(f"ID:{id_s}")
        return keys

    # Indeksiranje AGY podfoldera za agy_count i eventualne dopunske meta podatke
    agy_counts_by_key: dict[str, int] = {}
    agy_meta_by_key: dict[str, dict] = {}

    entries_by_slot: list[dict] = []
    key_to_slot: dict[str, int] = {}

    def _register_or_merge(
        raw_rec: dict,
        fallback_id: str = "",
        report_file: str = "",
        has_report: bool = False,
        is_online: bool = False,
        file_mtime: float = 0.0,
        from_memory: bool = False,
    ):
        if not isinstance(raw_rec, dict):
            return
        dev_id, serial, comp_name, manufacturer, model = _extract_meta(raw_rec, fallback_id=fallback_id)
        dkeys = _dedup_keys(dev_id, serial, comp_name)
        if not dkeys:
            return

        slot_idx = None
        for dk in dkeys:
            if dk in key_to_slot:
                slot_idx = key_to_slot[dk]
                break

        nested = raw_rec.get("latest_report") if isinstance(raw_rec.get("latest_report"), dict) else {}
        raw_ts = (
            raw_rec.get("timestamp")
            or raw_rec.get("completed_at")
            or raw_rec.get("last_seen")
            or nested.get("timestamp")
            or nested.get("completed_at")
        )
        ts_val, ts_iso = _parse_history_ts_and_iso(raw_ts, fname=report_file)
        if ts_val <= 0.0 and file_mtime > 0.0:
            ts_val = float(file_mtime)
            try:
                ts_iso = datetime.fromtimestamp(ts_val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                ts_iso = ""

        if slot_idx is None:
            slot = {
                "raw": dict(raw_rec),
                "device_id": dev_id or comp_name,
                "serial": serial,
                "computer_name": comp_name or dev_id,
                "manufacturer": manufacturer,
                "model": model,
                "timestamp": ts_val,
                "timestamp_iso": ts_iso,
                "report_file": os.path.basename(report_file) if report_file else "",
                "has_report": bool(has_report),
                "is_online": bool(is_online),
                "from_memory": bool(from_memory),
                "keys": set(dkeys),
            }
            slot_idx = len(entries_by_slot)
            entries_by_slot.append(slot)
            for dk in dkeys:
                key_to_slot[dk] = slot_idx
            return

        slot = entries_by_slot[slot_idx]
        # Spajanje postojećeg i novog zapisa bez gubitka važnih polja
        existing_raw = slot["raw"]
        if from_memory:
            merged_raw = dict(existing_raw)
            for k, v in raw_rec.items():
                if v not in (None, "", {}, []):
                    if k == "autopilot":
                        merged_raw["autopilot"] = merge_autopilot_status(existing_raw.get("autopilot"), v)
                    elif k == "latest_report" and isinstance(v, dict):
                        if not isinstance(merged_raw.get("latest_report"), dict) or not merged_raw.get("latest_report"):
                            merged_raw["latest_report"] = v
                    else:
                        merged_raw[k] = v
            slot["raw"] = merged_raw
            slot["is_online"] = bool(slot["is_online"] or is_online)
            slot["from_memory"] = True
            if has_report:
                slot["has_report"] = True
        else:
            # Disk fajl (stariji od već viđenog ili noviji): dopuni prazna polja i sačuvaj najnoviji report_file
            merged_raw = dict(raw_rec)
            for k, v in existing_raw.items():
                if v not in (None, "", {}, []):
                    if k == "autopilot":
                        merged_raw["autopilot"] = merge_autopilot_status(raw_rec.get("autopilot"), v)
                    else:
                        merged_raw[k] = v
            slot["raw"] = merged_raw
            if has_report:
                slot["has_report"] = True
            if report_file and not slot["report_file"]:
                slot["report_file"] = os.path.basename(report_file)

        if dev_id and (not slot["device_id"] or slot["device_id"].startswith("DESKTOP-")):
            slot["device_id"] = dev_id
        if serial and not slot["serial"]:
            slot["serial"] = serial
        if comp_name and (not slot["computer_name"] or (comp_name.startswith("TK-") and slot["computer_name"].startswith("DESKTOP-"))):
            slot["computer_name"] = comp_name
        if manufacturer and not slot["manufacturer"]:
            slot["manufacturer"] = manufacturer
        if model and not slot["model"]:
            slot["model"] = model
        if ts_val > slot["timestamp"]:
            slot["timestamp"] = ts_val
            if ts_iso:
                slot["timestamp_iso"] = ts_iso

        for dk in dkeys:
            slot["keys"].add(dk)
            key_to_slot[dk] = slot_idx

    # 1. Skeniranje reports_dir (bez praćenja symlinkova, bez path traversala)
    if reports_dir and os.path.isdir(reports_dir) and not os.path.islink(reports_dir):
        real_base = os.path.realpath(reports_dir)
        json_files = []
        try:
            with os.scandir(reports_dir) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        name = entry.name
                        if ".." in name or "/" in name or "\\" in name:
                            continue
                        if entry.is_file(follow_symlinks=False):
                            low = name.lower()
                            if not low.endswith(".json") or low.endswith(".tmp") or low == "device_info.json":
                                continue
                            fp = entry.path
                            if os.path.commonpath([real_base, os.path.realpath(fp)]) != real_base:
                                continue
                            st = entry.stat(follow_symlinks=False)
                            json_files.append((float(st.st_mtime), name, fp))
                        elif entry.is_dir(follow_symlinks=False):
                            sub_path = entry.path
                            if os.path.commonpath([real_base, os.path.realpath(sub_path)]) != real_base:
                                continue
                            # Brojanje AGY sesija u sub_path/sessions/
                            sess_dir = os.path.join(sub_path, "sessions")
                            sess_cnt = 0
                            if os.path.isdir(sess_dir) and not os.path.islink(sess_dir):
                                try:
                                    with os.scandir(sess_dir) as sit:
                                        for se in sit:
                                            if not se.is_symlink() and se.is_file(follow_symlinks=False) and se.name.lower().endswith(".json"):
                                                sess_cnt += 1
                                except OSError:
                                    pass
                            dinfo_path = os.path.join(sub_path, "DEVICE_INFO.json")
                            dinfo = {}
                            if os.path.isfile(dinfo_path) and not os.path.islink(dinfo_path):
                                try:
                                    with open(dinfo_path, "r", encoding="utf-8") as df:
                                        loaded = json.load(df)
                                        if isinstance(loaded, dict):
                                            dinfo = loaded
                                except Exception:
                                    dinfo = {}
                            d_id, d_sn, d_cn, _, _ = _extract_meta(dinfo, fallback_id=name)
                            sub_keys = _dedup_keys(d_id, d_sn, d_cn or name)
                            for sk in sub_keys:
                                if sess_cnt > agy_counts_by_key.get(sk, 0):
                                    agy_counts_by_key[sk] = sess_cnt
                                if dinfo and sk not in agy_meta_by_key:
                                    agy_meta_by_key[sk] = dinfo
                    except (OSError, ValueError):
                        continue
        except OSError:
            json_files = []

        # Sortiraj po mtime opadajuće (najnoviji prvi)
        json_files.sort(key=lambda x: x[0], reverse=True)
        for mtime, fname, fp in json_files:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    continue
                _register_or_merge(
                    raw_rec=data,
                    fallback_id=os.path.splitext(fname)[0],
                    report_file=os.path.basename(fname),
                    has_report=True,
                    is_online=False,
                    file_mtime=mtime,
                    from_memory=False,
                )
            except Exception:
                continue

    # 2. Spajanje sa aktivnim fleet_devices iz memorije
    if isinstance(fleet_devices, dict):
        for dev_key, dev in fleet_devices.items():
            if not isinstance(dev, dict):
                continue
            has_mem_rep = bool(
                (isinstance(dev.get("latest_report"), dict) and dev.get("latest_report"))
                or dev.get("latest_report_file")
                or dev.get("_has_in_memory_report")
            )
            rep_base = os.path.basename(str(dev.get("latest_report_file") or "")) if dev.get("latest_report_file") else ""
            _register_or_merge(
                raw_rec=dev,
                fallback_id=str(dev_key),
                report_file=rep_base,
                has_report=has_mem_rep,
                is_online=bool(dev.get("is_online")),
                file_mtime=0.0,
                from_memory=True,
            )

    # 3. Formiranje kanonskih sažetaka
    all_items: list[dict] = []
    for slot in entries_by_slot:
        rec = slot["raw"]
        nested = rec.get("latest_report") if isinstance(rec.get("latest_report"), dict) else {}

        # Dopuna AGY brojača iz AGY podfoldera ili iz polja zapisa
        agy_count = 0
        for val in (rec.get("agy_count"), nested.get("agy_count")):
            if isinstance(val, int) and not isinstance(val, bool) and val > agy_count:
                agy_count = val
        for sk in slot["keys"]:
            if agy_counts_by_key.get(sk, 0) > agy_count:
                agy_count = agy_counts_by_key[sk]
        status_label = str(rec.get("status_label") or nested.get("status_label") or "").strip()
        if agy_count == 0 and ("AGY" in status_label.upper() or str(rec.get("agy_status") or "").strip()):
            agy_count = 1

        # Handover status
        eval_rec = dict(rec)
        if slot["has_report"] and not eval_rec.get("latest_report_file"):
            eval_rec["_has_in_memory_report"] = True
        handover_status = compute_handover_status(eval_rec)

        if not status_label:
            if handover_status == "READY":
                status_label = "Zavrseno"
            elif handover_status == "READY_WITH_NOTE":
                status_label = "Napomena"
            elif handover_status == "FAILED":
                status_label = "Kvar"
            elif slot["is_online"]:
                status_label = "Aktivno"
            else:
                status_label = "NEEDS_ATTENTION" if handover_status == "NEEDS_SERVICE" else "Offline"

        # Autopilot
        raw_ap = rec.get("autopilot") if isinstance(rec.get("autopilot"), dict) and rec.get("autopilot") else nested.get("autopilot")
        ap_out = None
        if isinstance(raw_ap, dict) and raw_ap:
            if has_canonical_autopilot_fields(raw_ap) or _ap_clean_str(raw_ap.get("status"), 64).upper() in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT"):
                ap_out = normalize_autopilot_payload(raw_ap)
            else:
                ap_out = dict(raw_ap)

        # HwTest sažetak
        raw_hwtest = rec.get("hwtest") if isinstance(rec.get("hwtest"), dict) and rec.get("hwtest") else nested.get("hwtest")
        hwtest_summary = _extract_hwtest_summary(raw_hwtest)

        # SMART i garancija
        smart_summary = _extract_smart_summary(rec, nested)
        warranty_summary = _extract_warranty_summary(rec, nested)

        # Trajanje
        dur_sec, dur_fmt = _parse_duration_sec_and_fmt(rec, nested)

        # Osiguraj isključivo basename za report_file (nikad puna host putanja)
        safe_report_file = os.path.basename(slot["report_file"]) if slot["report_file"] else ""

        item = {
            "device_id": slot["device_id"],
            "serial": slot["serial"],
            "computer_name": slot["computer_name"],
            "manufacturer": slot["manufacturer"],
            "model": slot["model"],
            "timestamp": float(slot["timestamp"] or 0.0),
            "timestamp_iso": slot["timestamp_iso"],
            "handover_status": handover_status,
            "status_label": status_label,
            "autopilot": ap_out,
            "hwtest_summary": hwtest_summary,
            "smart": smart_summary,
            "warranty": warranty_summary,
            "agy_count": int(agy_count),
            "duration_sec": int(dur_sec),
            "duration_formatted": dur_fmt,
            "has_report": bool(slot["has_report"]),
            "is_online": bool(slot["is_online"]),
            "report_file": safe_report_file,
        }
        all_items.append(item)

    # Najnoviji prvo
    all_items.sort(key=lambda x: (x["timestamp"], x["device_id"]), reverse=True)

    # 4. Pretraga (query)
    if q_norm:
        searched_items = [
            it for it in all_items
            if (
                q_norm in str(it.get("serial") or "").lower()
                or q_norm in str(it.get("computer_name") or "").lower()
                or q_norm in str(it.get("model") or "").lower()
                or q_norm in str(it.get("manufacturer") or "").lower()
                or q_norm in str(it.get("device_id") or "").lower()
            )
        ]
    else:
        searched_items = all_items

    def _matches_status(it: dict, flt: str) -> bool:
        ho = str(it.get("handover_status") or "").upper()
        lbl_l = str(it.get("status_label") or "").lower()
        if flt in ("ready", "spremno"):
            return ho == "READY"
        if flt in ("warning", "upozorenje"):
            return ho in ("READY_WITH_NOTE", "NEEDS_SERVICE") or lbl_l in ("upozorenje", "needs_attention")
        if flt in ("fail", "kvar"):
            return ho == "FAILED" or "kvar" in lbl_l
        if flt == "agy":
            return int(it.get("agy_count") or 0) > 0 or "agy" in lbl_l
        if flt == "autopilot":
            return _is_autopilot_flagged(it.get("autopilot"))
        return True

    counts = {
        "all": len(searched_items),
        "ready": sum(1 for it in searched_items if _matches_status(it, "ready")),
        "warning": sum(1 for it in searched_items if _matches_status(it, "warning")),
        "fail": sum(1 for it in searched_items if _matches_status(it, "fail")),
        "agy": sum(1 for it in searched_items if _matches_status(it, "agy")),
        "autopilot": sum(1 for it in searched_items if _matches_status(it, "autopilot")),
    }

    if sf_norm:
        filtered = [it for it in searched_items if _matches_status(it, sf_norm)]
    else:
        filtered = searched_items

    return {
        "status": "ok",
        "total": len(filtered),
        "counts": counts,
        "items": filtered[:eff_limit],
    }


