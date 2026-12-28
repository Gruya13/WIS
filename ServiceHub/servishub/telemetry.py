"""
servishub.telemetry
===================
Thread-safe skladište za telemetriju flote računara, aktivne sesije,
live logove i SSE pretplatnike.
"""

import os
import re
import sys
import time
import json
import uuid
import shutil
import threading
from collections import deque
from datetime import datetime, timezone
from servishub.drivers.cache import sanitize_id
from servishub.reports import (
    diagnostics_contract,
    compute_handover_status,
    _atomic_write_json,
    _atomic_write_text,
    _sanitize_report_license_fields,
    _filter_stale_session_errors,
    cleanup_stale_tmp_files,
    generate_markdown_report,
    has_canonical_autopilot_fields,
    is_enospc_error,
    is_partial_hwtest_payload,
    log_enospc_rate_limited,
    merge_app_statuses,
    merge_report_payloads,
    extract_image_profile,
    merge_image_profile,
    normalize_autopilot_payload,
    merge_autopilot_status,
    _parse_semver_tuple,
)

# IMP-131: Globalni lock za atomsku deduplikaciju i upsert završnih JSON kartona po install_session_id
REPORT_SESSION_LOCK = threading.Lock()

# IMP-123: Loopback / nespecifikovane IP adrese koje se ignorišu pri ažuriranju uređaja
_INVALID_DEVICE_IPS = frozenset({"127.0.0.1", "::1", "0.0.0.0", "::", "localhost"})


def is_ignored_loopback_ip(ip_val) -> bool:
    """Vraća True za loopback ili prazne IP adrese (127.0.0.1, ::1, 0.0.0.0, 127.x.x.x)."""
    if ip_val is None or isinstance(ip_val, bool):
        return True
    s = str(ip_val).strip().lower()
    if not s or s in _INVALID_DEVICE_IPS:
        return True
    if s.startswith("127.") or s.startswith("::ffff:127.") or s == "::ffff:0.0.0.0":
        return True
    return False


def merge_device_network_dict(existing_net, incoming_net) -> dict:
    """
    Spaja network dict uređaja uz zaštitu od loopback IP-a (IMP-123):
    zadržava prethodni validan LAN/Wi-Fi `network.ip` ako je dolazni loopback/prazan.
    """
    base = dict(existing_net) if isinstance(existing_net, dict) else {}
    inc = incoming_net if isinstance(incoming_net, dict) else {}

    existing_valid_ip = ""
    if not is_ignored_loopback_ip(base.get("ip")):
        existing_valid_ip = str(base.get("ip")).strip()

    merged = dict(base)
    for k, v in inc.items():
        if k == "ip" or v is None:
            continue
        merged[k] = v

    inc_ip = inc.get("ip")
    if not is_ignored_loopback_ip(inc_ip):
        merged["ip"] = str(inc_ip).strip()
    elif existing_valid_ip:
        merged["ip"] = existing_valid_ip
    elif "ip" in merged and is_ignored_loopback_ip(merged.get("ip")):
        merged.pop("ip", None)

    return merged


def apply_device_ip_update(rec: dict, incoming_ip=None, incoming_network=None, client_ip: str = "") -> None:
    """
    Ažurira `ip`, `network.ip` i `client_ip` polja zapisa uređaja (IMP-123),
    ignorišući loopback adrese (127.0.0.1, ::1, 0.0.0.0) i čuvajući prethodni validan LAN/Wi-Fi IP.
    """
    if not isinstance(rec, dict):
        return

    existing_net = rec.get("network") if isinstance(rec.get("network"), dict) else None
    if isinstance(incoming_network, dict):
        merged_net = merge_device_network_dict(existing_net, incoming_network)
        rec["network"] = merged_net
    elif existing_net is not None:
        cleaned_net = merge_device_network_dict(existing_net, None)
        rec["network"] = cleaned_net

    cur_net_ip = ""
    if isinstance(rec.get("network"), dict) and not is_ignored_loopback_ip(rec["network"].get("ip")):
        cur_net_ip = str(rec["network"]["ip"]).strip()

    existing_ip = "" if is_ignored_loopback_ip(rec.get("ip")) else str(rec.get("ip")).strip()
    existing_client_ip = "" if is_ignored_loopback_ip(rec.get("client_ip")) else str(rec.get("client_ip")).strip()

    valid_inc_ip = "" if is_ignored_loopback_ip(incoming_ip) else str(incoming_ip).strip()
    valid_client_ip = "" if is_ignored_loopback_ip(client_ip) else str(client_ip).strip()

    # 1. Polje `ip`: preferiraj dolazni validan `ip`, pa validan `network.ip`, pa postojeći validan `ip`
    if valid_inc_ip:
        rec["ip"] = valid_inc_ip
    elif cur_net_ip:
        rec["ip"] = cur_net_ip
    elif existing_ip:
        rec["ip"] = existing_ip
    elif "ip" in rec and is_ignored_loopback_ip(rec.get("ip")):
        rec.pop("ip", None)

    # 2. Polje `network.ip`: sinhronizuj ako `network` postoji a `network.ip` fali dok imamo validan `ip`
    if isinstance(rec.get("network"), dict) and is_ignored_loopback_ip(rec["network"].get("ip")):
        fallback_net_ip = valid_inc_ip or existing_ip
        if fallback_net_ip:
            rec["network"]["ip"] = fallback_net_ip
        else:
            rec["network"].pop("ip", None)

    # 3. Polje `client_ip`: nikad ne gazi validan LAN/Wi-Fi IP sa loopback adresom
    if valid_client_ip:
        rec["client_ip"] = valid_client_ip
    elif existing_client_ip:
        rec["client_ip"] = existing_client_ip
    elif valid_inc_ip:
        rec["client_ip"] = valid_inc_ip
    elif cur_net_ip:
        rec["client_ip"] = cur_net_ip
    elif existing_ip:
        rec["client_ip"] = existing_ip
    elif "client_ip" in rec and is_ignored_loopback_ip(rec.get("client_ip")):
        rec["client_ip"] = ""


def _report_completeness_rank(rep: dict) -> tuple:
    """Rang potpunosti JSON kartona radi izbora kanonskog fajla pri deduplikaciji (IMP-131)."""
    if not isinstance(rep, dict):
        return (0, 0, 0, 0, 0, 0)
    has_handover = 1 if isinstance(rep.get("handover_ready"), bool) else 0
    has_hwtest = 1 if isinstance(rep.get("hwtest"), dict) and bool(rep.get("hwtest")) else 0
    has_bm = 1 if isinstance(rep.get("benchmark"), dict) and bool(rep.get("benchmark")) else 0
    has_ap = 1 if isinstance(rep.get("autopilot"), dict) and bool(rep.get("autopilot")) else 0
    apps_val = rep.get("apps")
    has_apps = 1 if (isinstance(apps_val, dict) and len(apps_val) > 0) or (isinstance(apps_val, list) and len(apps_val) > 0) else 0
    dur = _parse_duration_seconds(rep.get("duration_seconds") or rep.get("duration"))
    if dur <= 0 and isinstance(rep.get("benchmark"), dict):
        dur = _parse_duration_seconds(rep["benchmark"].get("total_phase_duration_sec"))
    has_dur = 1 if dur > 0 else 0
    return (has_handover + has_hwtest + has_bm + has_apps + has_dur + has_ap, has_hwtest, has_bm, has_handover, has_dur, dur)


def find_existing_session_reports(reports_dir: str, install_session_id: str) -> list:
    """
    IMP-131: Pronalazi sve postojeće završne JSON kartone u `reports_dir` koji pripadaju
    datom `install_session_id`. Vraća listu tuple-ova `(filename, filepath, data, mtime)`
    sortiranu tako da je najbolji kanonski fajl prvi (preferira `YYYYMMDD_*_TK-*.json`
    u odnosu na `report_*.json`).
    """
    target_sid = str(install_session_id or "").strip()
    if not target_sid or not reports_dir or not os.path.isdir(reports_dir):
        return []
    target_sid_l = target_sid.lower()
    real_reports_dir = os.path.realpath(reports_dir)
    matches = []

    try:
        entries = os.listdir(reports_dir)
    except OSError:
        return []

    for fn in entries:
        fn_l = fn.lower()
        if not fn_l.endswith(".json") or fn_l.endswith(".tmp") or fn_l == "device_info.json":
            continue
        fp = os.path.join(reports_dir, fn)
        if os.path.islink(fp) or not os.path.isfile(fp):
            continue
        try:
            if os.path.commonpath([real_reports_dir, os.path.realpath(fp)]) != real_reports_dir:
                continue
            mtime = os.path.getmtime(fp)
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        sid = str(data.get("install_session_id") or "").strip()
        if sid and sid.lower() == target_sid_l:
            matches.append((fn, fp, data, mtime))

    def _canon_sort_key(item):
        fn, _, data, mtime = item
        fn_u = fn.upper()
        not_legacy_prefix = 0 if fn_u.startswith("REPORT_") else 1
        is_tk_file = 1 if "_TK-" in fn_u else 0
        return (not_legacy_prefix, is_tk_file, _report_completeness_rank(data), mtime)

    matches.sort(key=_canon_sort_key, reverse=True)
    return matches


def merge_session_report_payloads(existing_rep: dict, incoming_rep: dict) -> dict:
    """
    IMP-131: Spaja postojeći i dolazni karton za isti `install_session_id`, preferirajući:
    - potpunije polje (`hw`, `apps`, `system_summary`, `errors`),
    - noviji eksplicitan boolean `handover_ready` (nikad ne gazi bool sa `None`),
    - ne-null pozitivan `duration_seconds` / `duration_formatted`,
    - potpuniji `hwtest`, `autopilot`, `benchmark` (uklj. ugnježdene `phase_durations_sec`).
    """
    ex = existing_rep if isinstance(existing_rep, dict) else {}
    inc = incoming_rep if isinstance(incoming_rep, dict) else {}

    merged = merge_report_payloads(ex, inc)

    # 1. Zaštita trajanja: nikad ne gazi pozitivan duration_seconds sa None ili 0
    ex_dur = _parse_duration_seconds(ex.get("duration_seconds") or ex.get("duration"))
    if ex_dur <= 0 and isinstance(ex.get("benchmark"), dict):
        ex_dur = _parse_duration_seconds(ex["benchmark"].get("total_phase_duration_sec"))
    inc_dur = _parse_duration_seconds(inc.get("duration_seconds") or inc.get("duration"))
    if inc_dur <= 0 and isinstance(inc.get("benchmark"), dict):
        inc_dur = _parse_duration_seconds(inc["benchmark"].get("total_phase_duration_sec"))

    best_dur = max(ex_dur, inc_dur)
    if best_dur > 0:
        merged["duration_seconds"] = int(best_dur)
        inc_fmt = str(inc.get("duration_formatted") or "").strip()
        ex_fmt = str(ex.get("duration_formatted") or "").strip()
        if inc_dur >= ex_dur and inc_fmt and inc_fmt not in ("N/A", "0m 00s"):
            merged["duration_formatted"] = inc_fmt
        elif ex_fmt and ex_fmt not in ("N/A", "0m 00s") and ex_dur >= inc_dur:
            merged["duration_formatted"] = ex_fmt
        else:
            merged["duration_formatted"] = f"{int(best_dur) // 60}m {int(best_dur) % 60:02d}s"

    # 2. handover_ready: noviji eksplicitan boolean pobeđuje; None nikad ne gazi postojeći bool
    if isinstance(inc.get("handover_ready"), bool):
        merged["handover_ready"] = inc["handover_ready"]
    elif isinstance(ex.get("handover_ready"), bool):
        merged["handover_ready"] = ex["handover_ready"]

    # 3. hwtest: duboki merge (sačuvaj postojeće ako je dolazni prazan/None)
    ex_hwtest = ex.get("hwtest") if isinstance(ex.get("hwtest"), dict) and ex.get("hwtest") else None
    inc_hwtest = inc.get("hwtest") if isinstance(inc.get("hwtest"), dict) and inc.get("hwtest") else None
    if ex_hwtest and inc_hwtest:
        comb_hw = dict(ex_hwtest)
        for k, v in inc_hwtest.items():
            if isinstance(v, dict) and isinstance(comb_hw.get(k), dict):
                if v:
                    sub = dict(comb_hw[k])
                    for sk, sv in v.items():
                        if sv not in (None, "", [], {}):
                            sub[sk] = sv
                    comb_hw[k] = sub
            elif v not in (None, "", [], {}):
                comb_hw[k] = v
        merged["hwtest"] = comb_hw
    elif inc_hwtest:
        merged["hwtest"] = dict(inc_hwtest)
    elif ex_hwtest:
        merged["hwtest"] = dict(ex_hwtest)

    # 4. benchmark: duboki merge uključujući phase_durations_sec
    ex_bm = ex.get("benchmark") if isinstance(ex.get("benchmark"), dict) and ex.get("benchmark") else None
    inc_bm = inc.get("benchmark") if isinstance(inc.get("benchmark"), dict) and inc.get("benchmark") else None
    if ex_bm and inc_bm:
        comb_bm = dict(ex_bm)
        for k, v in inc_bm.items():
            if k == "phase_durations_sec" and isinstance(v, dict):
                old_ph = comb_bm.get("phase_durations_sec") if isinstance(comb_bm.get("phase_durations_sec"), dict) else {}
                new_ph = dict(old_ph)
                for pk, pv in v.items():
                    if pv not in (None, "") and (not isinstance(pv, (int, float)) or pv > 0 or pk not in new_ph):
                        new_ph[pk] = pv
                comb_bm["phase_durations_sec"] = new_ph
            elif isinstance(v, dict) and isinstance(comb_bm.get(k), dict):
                if v:
                    sub = dict(comb_bm[k])
                    for sk, sv in v.items():
                        if sv not in (None, "", [], {}):
                            sub[sk] = sv
                    comb_bm[k] = sub
            elif v not in (None, "", [], {}):
                comb_bm[k] = v
        merged["benchmark"] = comb_bm
    elif inc_bm:
        merged["benchmark"] = dict(inc_bm)
    elif ex_bm:
        merged["benchmark"] = dict(ex_bm)

    # 5. autopilot: strogo čuvanje zaključanog/potpunijeg nalaza
    merged_ap = merge_autopilot_status(ex.get("autopilot"), inc.get("autopilot"), default_source="report")
    if merged_ap:
        merged["autopilot"] = merged_ap

    # 6. install_session_id uvek sačuvan
    eff_sid = str(inc.get("install_session_id") or ex.get("install_session_id") or "").strip()
    if eff_sid:
        merged["install_session_id"] = eff_sid

    # 7. IMP-123: Ne čuvaj loopback IP u network / ip polju izveštaja
    if isinstance(ex.get("network"), dict) or isinstance(inc.get("network"), dict):
        merged["network"] = merge_device_network_dict(ex.get("network"), inc.get("network"))
    if is_ignored_loopback_ip(merged.get("ip")):
        if not is_ignored_loopback_ip(ex.get("ip")):
            merged["ip"] = str(ex["ip"]).strip()
        elif isinstance(merged.get("network"), dict) and not is_ignored_loopback_ip(merged["network"].get("ip")):
            merged["ip"] = str(merged["network"]["ip"]).strip()
        else:
            merged.pop("ip", None)

    return merged


def finalize_session_report_payload(payload: dict) -> dict:
    """Primenjuje standardnu sanitizaciju kartona (licence, image_type, autopilot, stale errors) pre atomskog upisa."""
    sanitized = _sanitize_report_license_fields(payload)
    if isinstance(sanitized.get("hw"), dict):
        if not sanitized["hw"].get("display") and sanitized.get("display"):
            sanitized["hw"]["display"] = sanitized["display"]
    elif sanitized.get("display"):
        sanitized["hw"] = {"display": sanitized["display"]}

    img_type, wim_ver, _ = extract_image_profile(sanitized)
    sanitized["image_type"] = img_type
    if wim_ver != "unknown" or "wim_version" in sanitized:
        sanitized["wim_version"] = wim_ver

    if isinstance(sanitized.get("autopilot"), dict) and sanitized["autopilot"]:
        ap_st = str(sanitized["autopilot"].get("status") or "").strip().upper()
        if has_canonical_autopilot_fields(sanitized["autopilot"]) or ap_st in ("AUTOPILOT", "LOCKED", "IMA_AUTOPILOT"):
            sanitized["autopilot"] = normalize_autopilot_payload(sanitized["autopilot"], default_source="report")

    if isinstance(sanitized.get("errors"), list) and sanitized["errors"]:
        sanitized["errors"] = _filter_stale_session_errors(sanitized, {}, sanitized["errors"])
    elif isinstance(sanitized.get("errors"), str) and sanitized["errors"].strip():
        filtered_errs = _filter_stale_session_errors(sanitized, {}, [sanitized["errors"]])
        sanitized["errors"] = filtered_errs[0] if filtered_errs else ""

    return sanitized

# IMP-102: Stroga serverska allowlista dozvoljenih daljinskih akcija (bez proizvoljnog shell/PS izvršavanja)
ALLOWED_REMOTE_COMMAND_ACTIONS = frozenset({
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
})

_MAX_COMMAND_PARAMS_BYTES = 8192
_ALLOWED_HOTFIX_MODES = frozenset({"scripts_only", "full_restart"})


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_iso_utc(value) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass
    return _utc_iso_now()


_REMOTE_CMD_STEP_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_REMOTE_CMD_VERSION_RE = re.compile(r"^[0-9A-Za-z.\-_]{1,32}$")


def validate_remote_command(action, params=None) -> tuple[str, dict]:
    """
    Strogo validira daljinsku komandu protiv serverske allowliste (IMP-102).
    Odbija svaku nepoznatu akciju ili arbitrarnu shell/PowerShell komandu podizanjem ValueError.
    """
    if not action or not isinstance(action, str) or not action.strip():
        raise ValueError("Polje 'action' je obavezno i mora biti neprazan string.")

    clean_action = action.strip().lower()
    if clean_action not in ALLOWED_REMOTE_COMMAND_ACTIONS:
        raise ValueError(
            f"Nepoznata ili nedozvoljena daljinska akcija '{action.strip()}'. "
            f"Dozvoljene akcije: {', '.join(sorted(ALLOWED_REMOTE_COMMAND_ACTIONS))}."
        )

    if params is None:
        clean_params = {}
    elif isinstance(params, dict):
        clean_params = dict(params)
    else:
        raise ValueError("Polje 'params' mora biti JSON objekat ako je navedeno.")

    try:
        serialized = json.dumps(clean_params, ensure_ascii=False)
    except (TypeError, ValueError) as ex:
        raise ValueError(f"Polje 'params' nije validan JSON objekat: {ex}")
    if len(serialized.encode("utf-8")) > _MAX_COMMAND_PARAMS_BYTES:
        raise ValueError(f"Polje 'params' prelazi maksimalnu dozvoljenu veličinu ({_MAX_COMMAND_PARAMS_BYTES} B).")

    if "step_id" in clean_params and clean_params["step_id"] is not None:
        if not isinstance(clean_params["step_id"], str):
            raise ValueError("Parametar 'step_id' mora biti validan string identifikator koraka.")
        clean_step = clean_params["step_id"].strip()
        if not _REMOTE_CMD_STEP_ID_RE.fullmatch(clean_step):
            raise ValueError("Parametar 'step_id' sadrži nedozvoljene znake ili neispravnu dužinu (1..64).")
        clean_params["step_id"] = clean_step

    if "version" in clean_params and clean_params["version"] is not None:
        if not isinstance(clean_params["version"], str):
            raise ValueError("Parametar 'version' mora biti validan string verzije.")
        clean_ver = clean_params["version"].strip()
        if not _REMOTE_CMD_VERSION_RE.fullmatch(clean_ver):
            raise ValueError("Parametar 'version' sadrži nedozvoljene znake ili neispravnu dužinu (1..32).")
        clean_params["version"] = clean_ver

    if clean_action in ("retry_phase", "jump_to_phase"):
        if clean_action == "jump_to_phase" and ("phase" not in clean_params or clean_params["phase"] is None):
            raise ValueError("Parametar 'phase' je obavezan za jump_to_phase i mora biti ceo broj između 2 i 6.")
        if "phase" in clean_params and clean_params["phase"] is not None:
            raw_p = clean_params["phase"]
            if isinstance(raw_p, bool):
                raise ValueError("Parametar 'phase' mora biti ceo broj između 2 i 6.")
            try:
                p_int = int(raw_p) if isinstance(raw_p, int) or (isinstance(raw_p, str) and raw_p.strip().isdigit()) else -1
            except (ValueError, TypeError):
                p_int = -1
            if p_int < 2 or p_int > 6:
                raise ValueError("Parametar 'phase' mora biti ceo broj između 2 i 6.")
            clean_params["phase"] = p_int
        if "clear_step_guard" in clean_params and not isinstance(clean_params["clear_step_guard"], bool):
            raise ValueError("Parametar 'clear_step_guard' mora biti boolean.")

    if clean_action == "apply_payload_update":
        if "mode" in clean_params and clean_params["mode"] is not None:
            mode_val = str(clean_params["mode"]).strip().lower()
            if mode_val not in _ALLOWED_HOTFIX_MODES:
                raise ValueError(f"Parametar 'mode' za apply_payload_update mora biti 'scripts_only' ili 'full_restart'.")
            clean_params["mode"] = mode_val
        if "target_phase" in clean_params and clean_params["target_phase"] is not None:
            raw_tp = clean_params["target_phase"]
            if isinstance(raw_tp, bool):
                raise ValueError("Parametar 'target_phase' mora biti ceo broj između 2 i 6.")
            try:
                tp_int = int(raw_tp) if isinstance(raw_tp, int) or (isinstance(raw_tp, str) and raw_tp.strip().isdigit()) else -1
            except (ValueError, TypeError):
                tp_int = -1
            if tp_int < 2 or tp_int > 6:
                raise ValueError("Parametar 'target_phase' mora biti ceo broj između 2 i 6.")
            clean_params["target_phase"] = tp_int

    if clean_action == "unlock_driver_gate":
        if "reason" in clean_params and clean_params["reason"] is not None:
            if not isinstance(clean_params["reason"], str) or len(clean_params["reason"]) > 500:
                raise ValueError("Parametar 'reason' za unlock_driver_gate mora biti string do 500 znakova.")

    return clean_action, clean_params


def normalize_command_record(raw_cmd, device_id: str = "") -> dict | None:
    """
    Standardizuje pending_commands zapis u kanonski objekat:
      {"command_id": "cmd_<uuid>", "device_id": ..., "action": "<allowlist_action>", "params": {...}, "created_at": "<iso_utc>"}
    uz povratnu kompatibilnost sa starim string/float formatom.
    """
    if isinstance(raw_cmd, str):
        act = raw_cmd.strip().lower()
        if act not in ALLOWED_REMOTE_COMMAND_ACTIONS:
            return None
        return {
            "command_id": f"cmd_{uuid.uuid4()}",
            "device_id": str(device_id or ""),
            "action": act,
            "params": {},
            "created_at": _utc_iso_now(),
        }
    if not isinstance(raw_cmd, dict):
        return None
    act = str(raw_cmd.get("action") or "").strip().lower()
    if act not in ALLOWED_REMOTE_COMMAND_ACTIONS:
        return None
    cmd_id = str(raw_cmd.get("command_id") or "").strip() or f"cmd_{uuid.uuid4()}"
    params = dict(raw_cmd.get("params")) if isinstance(raw_cmd.get("params"), dict) else {}
    return {
        "command_id": cmd_id,
        "device_id": str(raw_cmd.get("device_id") or device_id or ""),
        "action": act,
        "params": params,
        "created_at": _format_iso_utc(raw_cmd.get("created_at")),
    }


_HW_PLACEHOLDER_VALUES = {
    "",
    "n/a",
    "na",
    "unknown",
    "unknown model",
    "unknown serial",
    "unknown-pc",
    "none",
    "null",
    "pc",
    "standardni pc",
    "genericpc",
    "nepoznat model",
    "nepoznato",
    "nepoznat serijski",
    "nepoznat serijski broj",
    "system product name",
    "system serial number",
    "chassis serial number",
    "default string",
    "to be filled by o.e.m.",
    "not specified",
    "not available",
    "ucitavanje...",
    "učitavanje...",
    "ucitavanje",
    "učitavanje",
    "ucitavanje konfiguracije...",
    "učitavanje konfiguracije...",
    "ucitavanje konfiguracije",
    "učitavanje konfiguracije",
    "detekcija...",
    "detekcija",
    "loading...",
    "loading",
    "loading configuration...",
    "loading configuration",
    "detecting...",
    "detecting",
    "reading...",
    "reading",
    "加载中...",
    "加载中",
    "读取中...",
    "读取中",
    "正在加载...",
    "正在加载",
    "正在加载配置...",
    "正在加载配置",
    "检测中...",
    "检测中",
    "正在检测...",
    "正在检测",
    "未知",
    "未知型号",
    "未知序列号",
    "无",
    "未连接",
}

_VALID_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")


def is_placeholder_hw_value(value) -> bool:
    """Proverava da li je hardverska vrednost prazan string ili lokalizovani UI placeholder (sr/en/zh-CN)."""
    if value is None or isinstance(value, bool):
        return True
    s = str(value).strip()
    if not s:
        return True
    low = s.lower()
    if low in _HW_PLACEHOLDER_VALUES:
        return True
    if low.startswith((
        "učitavanje",
        "ucitavanje",
        "detekcija",
        "loading",
        "detecting",
        "reading",
        "加载中",
        "读取中",
        "正在加载",
        "检测中",
        "正在检测",
        "未知",
    )):
        return True
    if low.endswith(("...", "…")):
        return True
    return False


def is_valid_canonical_serial(value) -> bool:
    """Proverava da li je vrednost validan alfanumerički serijski broj / UUID a ne UI placeholder."""
    if is_placeholder_hw_value(value):
        return False
    s = str(value).strip()
    return bool(_VALID_SERIAL_RE.fullmatch(s))


def extract_hw_from_payload(payload: dict) -> dict:
    """Izdvaja i normalizuje hardverski blok iz različitih formata telemetrije."""
    if not isinstance(payload, dict):
        return {}
    hw = {}
    for src_key in ("hardware", "hw"):
        src = payload.get(src_key)
        if isinstance(src, dict):
            for k, v in src.items():
                if v is not None and str(v).strip() != "":
                    hw[k] = str(v).strip() if isinstance(v, str) else v

    tab_data = payload.get("tab_data")
    if isinstance(tab_data, dict) and isinstance(tab_data.get("hw"), dict):
        for k, v in tab_data["hw"].items():
            if v is not None and str(v).strip() != "" and is_placeholder_hw_value(hw.get(k)):
                hw[k] = str(v).strip() if isinstance(v, str) else v

    alias_map = (
        ("manufacturer", ("manufacturer", "oem")),
        ("model", ("model", "device_model", "model_info")),
        ("serial", ("serial", "serial_number", "device_serial")),
    )
    for target_key, candidates in alias_map:
        if is_placeholder_hw_value(hw.get(target_key)):
            for cand in candidates:
                val = payload.get(cand)
                if not is_placeholder_hw_value(val):
                    hw[target_key] = str(val).strip()
                    break

    return hw


def merge_hw_dicts(existing_hw: dict, incoming_hw: dict) -> dict:
    """
    Spaja postojeći i dolazni `hw` rečnik tako da placeholderi ili prazne
    vrednosti nikada ne pregaze već poznate validne hardverske podatke.
    """
    merged = {}
    if isinstance(existing_hw, dict):
        for k, v in existing_hw.items():
            if v is not None and str(v).strip() != "":
                merged[k] = v
    if isinstance(incoming_hw, dict):
        for k, v in incoming_hw.items():
            if v is None or str(v).strip() == "":
                continue
            cur = merged.get(k)
            if is_placeholder_hw_value(cur) or not is_placeholder_hw_value(v):
                merged[k] = v
    return merged


def _normalize_apps_summary(value):
    """Normalizuje apps_summary ako sadrzi ne-latinski/kineski tekst u standardni srpski zapis."""
    if not isinstance(value, str):
        return value
    s = value.strip()
    m = re.match(r"已安装\s*(\d+)\s*/\s*(\d+)\s*[•·]\s*进行中\s*(\d+)\s*[•·]\s*已跳过\s*(\d+)\s*[•·]\s*错误\s*(\d+)", s)
    if m:
        inst, tot, in_prog, skip, err = m.groups()
        return f"{inst} od {tot} instalirano • {in_prog} u toku • {skip} preskočeno • {err} grešaka"
    return value


def _parse_duration_seconds(val) -> int:
    """Parsira trajanje iz sekundi ili 'HH:MM:SS' / 'Xm Ys' formata u cele sekunde."""
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(val))
    raw = str(val).strip()
    if not raw:
        return 0
    if raw.isdigit():
        return int(raw)
    m_hms = re.fullmatch(r"(\d{1,3}):(\d{1,2}):(\d{1,2})", raw)
    if m_hms:
        return int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3))
    m_ms = re.fullmatch(r"(\d{1,3}):(\d{1,2})", raw)
    if m_ms:
        return int(m_ms.group(1)) * 60 + int(m_ms.group(2))
    total = 0
    matched = False
    for pat, mult in ((r"(\d+)\s*h", 3600), (r"(\d+)\s*m", 60), (r"(\d+)\s*s", 1)):
        m_u = re.search(pat, raw, re.IGNORECASE)
        if m_u:
            total += int(m_u.group(1)) * mult
            matched = True
    return total if matched else 0


class FleetStore:
    """
    Centralno in-memory skladište za telemetriju, sesije i logove radioničke flote.
    """

    def __init__(
        self,
        live_logs_dir: str = None,
        reports_dir: str = None,
        max_screen_frames_bytes: int = 256 * 1024 * 1024,
        screen_frame_ttl_sec: float = 60.0,
        live_log_retention_days: int = 30,
        max_sse_subscribers_total: int = 64,
        max_sse_subscribers_per_device: int = 8,
        live_log_max_files: int = 200,
        low_disk_prune_threshold_gb: float = 15.0,
    ):
        self.live_logs_dir = live_logs_dir
        self.reports_dir = reports_dir

        self.max_screen_frames_bytes = int(max_screen_frames_bytes)
        self.screen_frame_ttl_sec = float(screen_frame_ttl_sec)
        self.live_log_retention_days = int(live_log_retention_days)
        self.max_sse_subscribers_total = int(max_sse_subscribers_total)
        self.max_sse_subscribers_per_device = int(max_sse_subscribers_per_device)
        self.live_log_max_files = int(live_log_max_files)
        self.low_disk_prune_threshold_gb = float(low_disk_prune_threshold_gb)

        self.fleet_lock = threading.Lock()
        self.fleet_devices = {}      # device_id -> dict
        self.fleet_logs = {}         # device_id -> list of log lines
        self.fleet_subscribers = {}  # device_id -> list of (sub_queue, sub_lock)
        self._serial_index = {}      # UPPER_SERIAL -> canonical_device_key
        self._alias_index = {}       # UPPER_SANITIZED_NAME -> canonical_device_key
        self._last_log_prune_ts = 0.0
        self._enospc_lock = threading.Lock()
        self._last_enospc_log_ts = 0.0

        self.session_lock = threading.Lock()
        self.fleet_sessions = {}      # session_id -> dict
        self.session_subscribers = {} # session_id -> list of (sub_queue, sub_lock)

        # In-memory thread-safe bafer za frejmove ekrana (1 Hz screen mirror)
        self.screen_lock = threading.Lock()
        self.screen_frames = {}       # device_id -> {"frame": bytes, "size": int, "timestamp": float}

        # Thread-safe komandni red za daljinsko upravljanje (BIOS reboot, PXE, abort itd.)
        self.command_lock = threading.Lock()
        self.fleet_commands = {}      # device_id -> list of command dicts
        self.command_history = {}     # device_id -> list of command ack dicts (IMP-102)

        # Brojač aktivnih SSE pretplatnika za zaštitu memorije i niti
        self._sse_lock = threading.Lock()
        self._sse_total = 0
        self._sse_per_device = {}

        if self.reports_dir and os.path.isdir(self.reports_dir):
            self.load_historical_devices()
        if self.live_logs_dir and os.path.isdir(self.live_logs_dir):
            self.load_today_live_logs_tail(max_lines_per_device=50)

    def acquire_sse_slot(self, channel_key: str) -> bool:
        """Rezerviše SSE slot uz globalni i per-device limit."""
        key = str(channel_key or "global")
        with self._sse_lock:
            if self._sse_total >= self.max_sse_subscribers_total:
                return False
            per_cnt = self._sse_per_device.get(key, 0)
            if per_cnt >= self.max_sse_subscribers_per_device:
                return False
            self._sse_total += 1
            self._sse_per_device[key] = per_cnt + 1
            return True

    def release_sse_slot(self, channel_key: str) -> None:
        """Oslobađa prethodno rezervisani SSE slot."""
        key = str(channel_key or "global")
        with self._sse_lock:
            if self._sse_total > 0:
                self._sse_total -= 1
            cur = self._sse_per_device.get(key, 0)
            if cur <= 1:
                self._sse_per_device.pop(key, None)
            else:
                self._sse_per_device[key] = cur - 1

    def _extract_canonical_serial(self, payload: dict, hw_dict: dict = None) -> str:
        """Izdvaja kanonski serijski broj (ili SMBIOS UUID fallback) ako nije placeholder i ako je validan SN."""
        candidates = []
        if isinstance(payload, dict):
            candidates.extend([
                payload.get("serial_number"),
                payload.get("serial"),
                payload.get("device_serial"),
                payload.get("smbios_uuid"),
            ])
        if isinstance(hw_dict, dict):
            candidates.extend([
                hw_dict.get("serial"),
                hw_dict.get("serial_number"),
                hw_dict.get("smbios_uuid"),
            ])
        for cand in candidates:
            if is_valid_canonical_serial(cand):
                return str(cand).strip().upper()
        return ""

    def _merge_device_records_into_locked(self, target_key: str, source_key: str) -> None:
        """Spaja podatke starog zapisa u kanonski zapis i uklanja stari ključ (pozvati pod fleet_lock)."""
        if target_key == source_key or source_key not in self.fleet_devices:
            return
        src = self.fleet_devices.pop(source_key, None)
        if not isinstance(src, dict):
            return
        dst = self.fleet_devices.setdefault(target_key, {})
        if not dst.get("started_at") and src.get("started_at"):
            dst["started_at"] = src["started_at"]
        merged_ap = merge_autopilot_status(dst.get("autopilot"), src.get("autopilot"))
        if merged_ap:
            dst["autopilot"] = merged_ap
        if any(k in src or k in dst for k in ("image_type", "wim_version", "run_meta", "image_profile")):
            img_type, wim_ver = merge_image_profile(dst, src)
            dst["image_type"] = img_type
            if wim_ver != "unknown" or "wim_version" in dst or "wim_version" in src:
                dst["wim_version"] = wim_ver
        if isinstance(src.get("executed_commands"), list) and src["executed_commands"]:
            dst_exec = list(dst.get("executed_commands") or [])
            seen_cids = {str(x.get("command_id")) for x in dst_exec if isinstance(x, dict) and x.get("command_id")}
            for item in src["executed_commands"]:
                if isinstance(item, dict):
                    cid = str(item.get("command_id") or "")
                    if not cid or cid not in seen_cids:
                        dst_exec.append(dict(item))
                        if cid:
                            seen_cids.add(cid)
            dst["executed_commands"] = dst_exec[-50:]
        src_hw = src.get("hw") if isinstance(src.get("hw"), dict) else {}
        dst_hw = dst.get("hw") if isinstance(dst.get("hw"), dict) else {}
        merged_hw = merge_hw_dicts(src_hw, dst_hw)
        if merged_hw:
            dst["hw"] = merged_hw
        if is_placeholder_hw_value(dst.get("serial_number")) and not is_placeholder_hw_value(src.get("serial_number")):
            dst["serial_number"] = src["serial_number"]
        if not dst.get("hwtest") and isinstance(src.get("hwtest"), dict) and src["hwtest"]:
            dst["hwtest"] = src["hwtest"]
        if not dst.get("benchmark") and isinstance(src.get("benchmark"), dict) and src["benchmark"]:
            dst["benchmark"] = src["benchmark"]
        if source_key in self.fleet_logs:
            old_logs = self.fleet_logs.pop(source_key, [])
            if old_logs:
                cur_logs = self.fleet_logs.setdefault(target_key, [])
                self.fleet_logs[target_key] = (old_logs + cur_logs)[-5000:]
        self._alias_index[source_key.upper()] = target_key
        if src.get("computer_name"):
            self._alias_index[sanitize_id(str(src["computer_name"])).upper()] = target_key

    _TERMINAL_SESSION_FIELDS = (
        "status",
        "deployment_status",
        "handover_status",
        "handover_ready",
        "duration_seconds",
        "duration_formatted",
        "duration",
        "latest_report",
        "latest_report_file",
        "latest_report_md_file",
        "hwtest",
        "apps",
        "apps_summary",
        "errors",
        "has_errors",
        "completed_at",
        "diagnostics_status",
        "diagnostics_summary",
        "cooling_verified",
        "manual_check_required",
        "max_cpu_temp_c",
        "max_cpu_temp",
        "emergency_abort",
        "notes",
        "thermal_note",
        "benchmark",
        "_last_report_saved_ts",
        "_has_in_memory_report",
        "worker_progress",
    )

    @staticmethod
    def _is_terminal_device_record(rec: dict) -> bool:
        if not isinstance(rec, dict):
            return False
        if rec.get("phase") in (6, "6"):
            return True
        if rec.get("status_label") in ("Zavrseno", "Završeno", "NEEDS_ATTENTION", "Servisiran (AGY)", "Kvar (AGY)"):
            return True
        if bool(rec.get("latest_report")):
            return True
        return False

    def _reset_terminal_session_fields_locked(self, rec: dict) -> None:
        """Briše završna polja prethodne sesije iz in-memory zapisa pri novom startu (ne dira Logs/reports na disku)."""
        if not isinstance(rec, dict):
            return
        for field in self._TERMINAL_SESSION_FIELDS:
            rec.pop(field, None)

    def _handle_install_session_change_locked(
        self,
        dev_id: str,
        incoming_session_id: str,
        comp_name: str = "",
    ) -> bool:
        """
        IMP-69: Kada se za isti SN/uređaj promeni `install_session_id` (nova instalacija),
        čisti in-memory logove i stare alias/foreign-host tragove prethodne sesije.
        Vraća True ako je detektovana promena sesije i izvršeno čišćenje.
        """
        inc_sid = str(incoming_session_id or "").strip()
        if not inc_sid or not dev_id:
            return False

        rec = self.fleet_devices.get(dev_id)
        if not isinstance(rec, dict):
            return False

        prev_sid = str(rec.get("install_session_id") or "").strip()
        if not prev_sid:
            rec["install_session_id"] = inc_sid
            return False
        if prev_sid == inc_sid:
            return False

        # Nova instalacija za isti SN/uređaj: očisti stare in-memory logove i alias tragove
        self.fleet_logs[dev_id] = []
        raw_upper = sanitize_id(comp_name).upper() if comp_name else ""
        stale_aliases = [
            ak for ak, target in self._alias_index.items()
            if target == dev_id and (not raw_upper or ak != raw_upper)
        ]
        for ak in stale_aliases:
            self._alias_index.pop(ak, None)
            self.fleet_logs.pop(ak, None)

        self._reset_terminal_session_fields_locked(rec)
        for stale_field in ("foreign_hosts", "errors", "notes"):
            rec.pop(stale_field, None)
        rec["install_session_id"] = inc_sid
        rec["_session_logs_cleared"] = True
        return True

    def _resolve_device_key_locked(self, comp_name: str, canonical_sn: str = "", previous_hostname: str = "") -> str:
        """
        Određuje jedinstveni kanonski ključ u fleet_devices tako da promena hostname-a
        (npr. DESKTOP-* / W-AAD-* -> TK-LAPTOP-<SN>) nikada ne stvara duplikate za isti serijski broj
        ili previous_hostname, a placeholder vrednosti nikada ne zagađuju _serial_index / _alias_index (IMP-45, IMP-72).
        Pozvati pod fleet_lock.
        """
        raw_key = sanitize_id(comp_name)
        raw_upper = raw_key.upper()
        is_tk_incoming = raw_upper.startswith("TK-")
        is_comp_placeholder = is_placeholder_hw_value(comp_name) or raw_upper in ("", "UNKNOWN", "UNKNOWN-PC")

        if canonical_sn and not is_valid_canonical_serial(canonical_sn):
            canonical_sn = ""
        elif canonical_sn:
            canonical_sn = str(canonical_sn).strip().upper()

        prev_clean = ""
        prev_upper = ""
        if previous_hostname and not is_placeholder_hw_value(previous_hostname):
            prev_clean = sanitize_id(previous_hostname)
            if prev_clean and prev_clean.upper() not in ("", "UNKNOWN", "UNKNOWN-PC"):
                prev_upper = prev_clean.upper()
            else:
                prev_clean = ""

        existing_key = None
        if canonical_sn:
            idx_key = self._serial_index.get(canonical_sn)
            if idx_key and idx_key in self.fleet_devices:
                existing_key = idx_key
            else:
                for k, rec in self.fleet_devices.items():
                    if not isinstance(rec, dict):
                        continue
                    rec_sn = self._extract_canonical_serial(rec, rec.get("hw"))
                    if rec_sn and rec_sn == canonical_sn:
                        existing_key = k
                        break

        if not existing_key and prev_upper:
            prev_candidates = []
            aliased = self._alias_index.get(prev_upper)
            if aliased and aliased in self.fleet_devices:
                prev_candidates.append(aliased)
            if prev_clean in self.fleet_devices:
                prev_candidates.append(prev_clean)
            for k, rec in self.fleet_devices.items():
                if isinstance(rec, dict) and sanitize_id(str(rec.get("computer_name") or "")).upper() == prev_upper:
                    prev_candidates.append(k)
            for cand_k in prev_candidates:
                cand_rec = self.fleet_devices.get(cand_k)
                if not isinstance(cand_rec, dict):
                    continue
                cand_sn = self._extract_canonical_serial(cand_rec, cand_rec.get("hw"))
                if cand_sn and canonical_sn and cand_sn != canonical_sn:
                    continue
                existing_key = cand_k
                break

        if existing_key:
            if existing_key != raw_key:
                if is_tk_incoming and not str(existing_key).upper().startswith("TK-"):
                    self._merge_device_records_into_locked(raw_key, existing_key)
                    if canonical_sn:
                        self._serial_index[canonical_sn] = raw_key
                    if not is_comp_placeholder:
                        self._alias_index[raw_upper] = raw_key
                    if prev_upper:
                        self._alias_index[prev_upper] = raw_key
                    return raw_key
                if not is_comp_placeholder:
                    self._alias_index[raw_upper] = existing_key
                if prev_upper:
                    self._alias_index[prev_upper] = existing_key
                if canonical_sn:
                    self._serial_index[canonical_sn] = existing_key
                return existing_key
            if canonical_sn:
                self._serial_index[canonical_sn] = existing_key
            if not is_comp_placeholder:
                self._alias_index[raw_upper] = existing_key
            if prev_upper:
                self._alias_index[prev_upper] = existing_key
            return existing_key

        alias_key = self._alias_index.get(raw_upper) if not is_comp_placeholder else None
        if alias_key and alias_key in self.fleet_devices:
            if canonical_sn:
                alias_rec = self.fleet_devices.get(alias_key)
                alias_sn = (
                    self._extract_canonical_serial(alias_rec, alias_rec.get("hw"))
                    if isinstance(alias_rec, dict)
                    else ""
                )
                # IMP-45: Ako alias_key ukazuje na drugi uređaj (drugačiji SN ili tuđi zapis kad ovaj uređaj ima svoj SN),
                # očisti zatrovani alias i veži raw_upper na sopstveni raw_key!
                if (alias_sn and alias_sn != canonical_sn) or (
                    alias_key != raw_key and not str(alias_key).upper().startswith("TK-")
                ):
                    self._serial_index[canonical_sn] = raw_key
                    self._alias_index[raw_upper] = raw_key
                    if prev_upper:
                        self._alias_index[prev_upper] = raw_key
                    return raw_key
                self._serial_index[canonical_sn] = alias_key
                self._alias_index[raw_upper] = alias_key
                if prev_upper:
                    self._alias_index[prev_upper] = alias_key
            return alias_key

        if canonical_sn:
            self._serial_index[canonical_sn] = raw_key
            if not is_comp_placeholder:
                self._alias_index[raw_upper] = raw_key
            if prev_upper:
                self._alias_index[prev_upper] = raw_key
        elif not is_comp_placeholder and raw_upper not in self._alias_index:
            self._alias_index[raw_upper] = raw_key
        return raw_key

    def _consolidate_historical_duplicates_locked(self) -> None:
        """Jednokratno spaja istorijske duplikate sa istim serijskim brojem u korist TK-* zapisa."""
        by_serial = {}
        for k, rec in list(self.fleet_devices.items()):
            if not isinstance(rec, dict):
                continue
            sn = self._extract_canonical_serial(rec, rec.get("hw"))
            if not sn:
                continue
            by_serial.setdefault(sn, []).append(k)

        for sn, keys in by_serial.items():
            if len(keys) <= 1:
                self._serial_index[sn] = keys[0]
                continue
            keys_sorted = sorted(
                keys,
                key=lambda k: (
                    1 if str(k).upper().startswith("TK-") else 0,
                    float(self.fleet_devices.get(k, {}).get("last_seen", 0.0) or 0.0),
                ),
                reverse=True,
            )
            winner = keys_sorted[0]
            for loser in keys_sorted[1:]:
                self._merge_device_records_into_locked(winner, loser)
            self._serial_index[sn] = winner

    def _parse_report_timestamp(self, data: dict, filepath: str) -> float:
        """Parsira vremensku oznaku iz JSON podataka ili vraća mtime fajla."""
        raw_ts = data.get("timestamp") or data.get("last_seen")
        if raw_ts is not None:
            if isinstance(raw_ts, (int, float)):
                return float(raw_ts)
            if isinstance(raw_ts, str):
                try:
                    return datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp()
                except Exception:
                    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d_%H%M%S", "%Y-%m-%dT%H:%M:%S"):
                        try:
                            return datetime.strptime(raw_ts, fmt).timestamp()
                        except ValueError:
                            pass
        try:
            return os.path.getmtime(filepath)
        except Exception:
            return 0.0

    def _load_report_file(self, filepath: str):
        """Bezbedno učitava pojedinačni .json izveštaj u fleet_devices."""
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return

        if not isinstance(data, dict):
            return

        comp_name = data.get("computer_name") or data.get("device_id") or data.get("serial_number")
        if not comp_name:
            return

        dev_id = sanitize_id(comp_name)
        file_ts = self._parse_report_timestamp(data, filepath)

        with self.fleet_lock:
            existing = self.fleet_devices.get(dev_id)
            if existing:
                existing_ts = existing.get("last_seen", 0.0)
                if file_ts <= existing_ts:
                    return

            status_raw = data.get("status", "COMPLETED")
            status_label = "Zavrseno"
            if data.get("status_label") in ("Servisiran (AGY)", "Kvar (AGY)"):
                status_label = data.get("status_label")
            elif existing and existing.get("status_label") in ("Servisiran (AGY)", "Kvar (AGY)"):
                status_label = existing["status_label"]
            elif status_raw in ("COMPLETED", "SUCCESS", "OK"):
                status_label = "Zavrseno"
            else:
                status_label = data.get("status_label", "Zavrseno")

            hw_data = extract_hw_from_payload(data)
            serial_val = data.get("serial_number") or data.get("serial", "")
            if is_placeholder_hw_value(serial_val) and not is_placeholder_hw_value(hw_data.get("serial")):
                serial_val = hw_data.get("serial", "")

            dur_sec = data.get("duration_seconds", 0)
            dur_fmt = data.get("duration_formatted", "N/A")
            if (not dur_sec or dur_sec == 0) and data.get("duration"):
                parsed_dur = _parse_duration_seconds(data.get("duration"))
                if parsed_dur > 0:
                    dur_sec = parsed_dur
                    if not dur_fmt or dur_fmt == "N/A":
                        dur_fmt = f"{dur_sec // 60}m {dur_sec % 60:02d}s"

            img_type, wim_ver, _ = extract_image_profile(data)
            record = {
                "computer_name": comp_name,
                "device_id": data.get("device_id") or dev_id,
                "serial_number": serial_val,
                "chassis": data.get("chassis", ""),
                "status": status_raw,
                "status_label": status_label,
                "phase": 5,
                "worker_progress": 100,
                "duration_formatted": dur_fmt,
                "duration_seconds": dur_sec,
                "image_type": img_type,
                "wim_version": wim_ver,
                "apps": data.get("apps", {}),
                "system_summary": data.get("system_summary", {}),
                "hw": hw_data,
                "autopilot": data.get("autopilot", {}),
                "last_seen": file_ts,
                "is_online": False,
                "latest_report_file": filepath,
                "latest_report": data,
            }
            if "warranty" in data:
                record["warranty"] = data["warranty"]
            if "oem" in data:
                record["oem"] = data["oem"]
            if "errors" in data:
                record["errors"] = data["errors"]
                if data["errors"]:
                    record["has_errors"] = True

            hist_sensors = self._extract_telemetry_sensors(data)
            record.update(hist_sensors)

            self.fleet_devices[dev_id] = record

    def _load_device_info_dir(self, dirpath: str, filepath: str):
        """Bezbedno učitava AGY sesiju sa DEVICE_INFO.json u fleet_devices."""
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return

        if not isinstance(data, dict):
            return

        comp_name = (
            data.get("computer_name")
            or data.get("device_tag")
            or os.path.basename(dirpath)
            or data.get("device_id")
            or data.get("serial_number")
        )
        if not comp_name:
            return

        dev_id = sanitize_id(comp_name)
        file_ts = self._parse_report_timestamp(data, filepath)

        serial_val = (
            data.get("serial_number")
            or data.get("serial", "")
            or (data.get("hardware") if isinstance(data.get("hardware"), dict) else {}).get("serial_number", "")
        )

        status_raw = data.get("status", "COMPLETED")
        status_label = data.get("status_label") or "Servisiran (AGY)"
        if status_label not in ("Servisiran (AGY)", "Kvar (AGY)"):
            status_label = "Servisiran (AGY)"

        with self.fleet_lock:
            existing = self.fleet_devices.get(dev_id)
            if existing:
                existing_ts = existing.get("last_seen", 0.0)
                if file_ts > existing_ts:
                    record = {
                        "computer_name": comp_name,
                        "device_id": data.get("device_id") or dev_id,
                        "serial_number": serial_val,
                        "chassis": data.get("chassis", ""),
                        "status": status_raw,
                        "status_label": status_label,
                        "phase": 5,
                        "worker_progress": 100,
                        "duration_formatted": data.get("duration_formatted", "N/A"),
                        "duration_seconds": data.get("duration_seconds", 0),
                        "apps": data.get("apps", {}),
                        "system_summary": data.get("system_summary", {}),
                        "hw": data.get("hw") or data.get("hardware") or {},
                        "autopilot": data.get("autopilot", {}),
                        "last_seen": file_ts,
                        "is_online": False,
                        "latest_report_file": filepath,
                        "latest_report": data,
                    }
                    if "warranty" in data:
                        record["warranty"] = data["warranty"]
                    if "oem" in data:
                        record["oem"] = data["oem"]
                    if "errors" in data:
                        record["errors"] = data["errors"]
                        if data["errors"]:
                            record["has_errors"] = True
                    hist_sensors = self._extract_telemetry_sensors(data)
                    record.update(hist_sensors)
                    self.fleet_devices[dev_id] = record
                else:
                    if existing.get("status_label") not in ("Servisiran (AGY)", "Kvar (AGY)"):
                        existing["status_label"] = status_label
                    if "warranty" in data and "warranty" not in existing:
                        existing["warranty"] = data["warranty"]
                    if "oem" in data and "oem" not in existing:
                        existing["oem"] = data["oem"]
                    hist_sensors = self._extract_telemetry_sensors(data)
                    for sf, val in hist_sensors.items():
                        if sf not in existing:
                            existing[sf] = val
            else:
                record = {
                    "computer_name": comp_name,
                    "device_id": data.get("device_id") or dev_id,
                    "serial_number": serial_val,
                    "chassis": data.get("chassis", ""),
                    "status": status_raw,
                    "status_label": status_label,
                    "phase": 5,
                    "worker_progress": 100,
                    "duration_formatted": data.get("duration_formatted", "N/A"),
                    "duration_seconds": data.get("duration_seconds", 0),
                    "apps": data.get("apps", {}),
                    "system_summary": data.get("system_summary", {}),
                    "hw": data.get("hw") or data.get("hardware") or {},
                    "autopilot": data.get("autopilot", {}),
                    "last_seen": file_ts,
                    "is_online": False,
                    "latest_report_file": filepath,
                    "latest_report": data,
                }
                if "warranty" in data:
                    record["warranty"] = data["warranty"]
                if "oem" in data:
                    record["oem"] = data["oem"]
                if "errors" in data:
                    record["errors"] = data["errors"]
                    if data["errors"]:
                        record["has_errors"] = True
                hist_sensors = self._extract_telemetry_sensors(data)
                record.update(hist_sensors)
                self.fleet_devices[dev_id] = record

    def load_historical_devices(self):
        """
        Učitava arhivirane servisne izveštaje i AGY sesije iz reports_dir
        i popunjava in-memory skladište fleet_devices.
        """
        if not self.reports_dir or not os.path.isdir(self.reports_dir):
            return

        try:
            entries = sorted(os.listdir(self.reports_dir))
        except Exception as e:
            print(f"[WARN] Neuspeh čitanja reports_dir ({self.reports_dir}): {e}", file=sys.stderr)
            return

        # 1. Pojedinačni .json fajlovi (npr. report_*.json ili 2026*.json)
        for entry in entries:
            entry_path = os.path.join(self.reports_dir, entry)
            if os.path.isfile(entry_path) and entry.lower().endswith(".json"):
                self._load_report_file(entry_path)

        # 2. Poddirektorijumi sa DEVICE_INFO.json (npr. AGY sesije)
        for entry in entries:
            entry_path = os.path.join(self.reports_dir, entry)
            if os.path.isdir(entry_path):
                dinfo_path = os.path.join(entry_path, "DEVICE_INFO.json")
                if os.path.isfile(dinfo_path):
                    self._load_device_info_dir(entry_path, dinfo_path)

        with self.fleet_lock:
            self._consolidate_historical_duplicates_locked()

    def load_today_live_logs_tail(self, max_lines_per_device: int = 50, max_devices: int = 200) -> int:
        """
        IMP-56: Pri startu servisa učitava rep postojećih današnjih `logs/live/*.log`
        fajlova (podrazumevano poslednjih 50 linija po uređaju), strogo bez praćenja symlinkova.
        """
        if not self.live_logs_dir or os.path.islink(self.live_logs_dir) or not os.path.isdir(self.live_logs_dir):
            return 0
        real_live_dir = os.path.realpath(self.live_logs_dir)
        today_str = datetime.now().strftime("%Y%m%d")
        prefix = "servis_deploy_"
        suffix = f"_{today_str}.log"
        loaded_devices = 0

        try:
            with os.scandir(real_live_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return 0

        for entry in entries:
            if max_devices > 0 and loaded_devices >= max_devices:
                break
            try:
                fname = entry.name
                if not (fname.startswith(prefix) and fname.endswith(suffix)):
                    continue
                if ".." in fname or "/" in fname or "\\" in fname:
                    continue
                if entry.is_symlink() or os.path.islink(entry.path) or not entry.is_file(follow_symlinks=False):
                    continue
                real_fpath = os.path.realpath(entry.path)
                if os.path.commonpath([real_live_dir, real_fpath]) != real_live_dir:
                    continue
                raw_dev = fname[len(prefix):-len(suffix)]
                if not raw_dev:
                    continue
                with open(real_fpath, "r", encoding="utf-8", errors="ignore") as f:
                    tail = deque((line.rstrip("\r\n") for line in f if line.strip()), maxlen=max(1, int(max_lines_per_device)))
                tail_lines = list(tail)
                if not tail_lines:
                    continue
                with self.fleet_lock:
                    target_key = self._resolve_device_key_locked(raw_dev)
                    if not self.fleet_logs.get(target_key):
                        self.fleet_logs[target_key] = tail_lines
                loaded_devices += 1
            except (OSError, ValueError):
                continue

        return loaded_devices

    def _log_disk_error_rate_limited(self, prefix: str, err: Exception, interval_sec: float = 60.0) -> bool:
        """Ispisuje disk grešku uz rate-limit od 1x na 60s za ENOSPC (IMP-36)."""
        now = time.time()
        if is_enospc_error(err):
            with self._enospc_lock:
                if self._last_enospc_log_ts > 0.0 and (now - self._last_enospc_log_ts) < float(interval_sec):
                    return False
                self._last_enospc_log_ts = now
            print(f"[ERROR] {prefix}: {err} (ENOSPC rate-limited 1x/{int(interval_sec)}s)", file=sys.stderr)
            return True
        print(f"[ERROR] {prefix}: {err}", file=sys.stderr)
        return True

    def _get_protected_active_log_prefixes(self, now: float) -> set[str]:
        """Vraća skup sanitizovanih prefiksa uređaja aktivnih u zadnja 24h (koji se ne smeju brisati pri retenciji)."""
        protected = set()
        cutoff_24h = now - 86400.0
        with self.fleet_lock:
            for dev_k, rec in self.fleet_devices.items():
                if not isinstance(rec, dict):
                    continue
                last_seen = float(rec.get("last_seen", 0.0) or 0.0)
                if last_seen >= cutoff_24h and not self._is_terminal_device_record(rec):
                    protected.add(sanitize_id(str(dev_k)))
                    if rec.get("computer_name"):
                        protected.add(sanitize_id(str(rec["computer_name"])))
                    if rec.get("device_id"):
                        protected.add(sanitize_id(str(rec["device_id"])))
        return {p for p in protected if p}

    def _prune_old_disk_logs(self, now: float = None, force: bool = False) -> dict:
        """
        Bezbedna automatska retencija live logova i bajatih .tmp fajlova (IMP-36):
        - Briše .tmp fajlove starije od 1h u live_logs_dir i reports_dir.
        - Briše servis_deploy_*.log fajlove starije od live_log_retention_days.
        - Kada je slobodan prostor < low_disk_prune_threshold_gb (15 GB) ili broj fajlova > live_log_max_files,
          briše najstarije logove starije od 24h bez diranja trenutno aktivnih uređaja iz zadnja 24h.
        - Strogo bez praćenja symlinkova i bez path traversal-a.
        """
        cur_ts = float(now) if now is not None else time.time()
        stats = {"removed_logs": 0, "removed_tmp": 0}
        if not force and (cur_ts - self._last_log_prune_ts) < 3600.0:
            return stats
        self._last_log_prune_ts = cur_ts

        if self.reports_dir and os.path.isdir(self.reports_dir) and not os.path.islink(self.reports_dir):
            stats["removed_tmp"] += cleanup_stale_tmp_files(self.reports_dir, max_age_sec=3600.0, now=cur_ts)
        if self.live_logs_dir and os.path.isdir(self.live_logs_dir) and not os.path.islink(self.live_logs_dir):
            stats["removed_tmp"] += cleanup_stale_tmp_files(self.live_logs_dir, max_age_sec=3600.0, now=cur_ts)

        if self.live_log_retention_days <= 0 or not self.live_logs_dir or not os.path.isdir(self.live_logs_dir) or os.path.islink(self.live_logs_dir):
            return stats

        real_live_dir = os.path.realpath(self.live_logs_dir)
        cutoff = cur_ts - (self.live_log_retention_days * 86400.0)
        cutoff_24h = cur_ts - 86400.0
        protected_prefixes = self._get_protected_active_log_prefixes(cur_ts)

        low_disk = False
        if self.low_disk_prune_threshold_gb > 0:
            try:
                du = shutil.disk_usage(real_live_dir)
                free_gb = du.free / (1024.0 ** 3)
                if free_gb < self.low_disk_prune_threshold_gb:
                    low_disk = True
            except OSError:
                pass

        remaining_candidates = []
        try:
            with os.scandir(self.live_logs_dir) as it:
                entries = list(it)
        except OSError:
            return stats

        for entry in entries:
            try:
                fname = entry.name
                if not (fname.startswith("servis_deploy_") and fname.endswith(".log")):
                    continue
                if ".." in fname or "/" in fname or "\\" in fname:
                    continue
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                fpath = entry.path
                if os.path.islink(fpath):
                    continue
                real_fpath = os.path.realpath(fpath)
                if os.path.commonpath([real_live_dir, real_fpath]) != real_live_dir:
                    continue
                st = entry.stat(follow_symlinks=False)
                mtime = float(st.st_mtime)

                is_protected = mtime >= cutoff_24h
                if not is_protected and protected_prefixes:
                    for pref in protected_prefixes:
                        if fname.startswith(f"servis_deploy_{pref}_"):
                            is_protected = True
                            break

                if mtime < cutoff and not is_protected:
                    os.remove(fpath)
                    stats["removed_logs"] += 1
                else:
                    remaining_candidates.append((mtime, fpath, is_protected))
            except (OSError, ValueError):
                continue

        # Dodatno čišćenje pri niskom prostoru na disku (< 15 GB) ili prekoračenju maksimalnog broja log fajlova
        max_files = self.live_log_max_files if self.live_log_max_files > 0 else 200
        if low_disk:
            max_files = min(max_files, 50)

        if len(remaining_candidates) > max_files or low_disk:
            remaining_candidates.sort(key=lambda item: item[0])
            total_rem = len(remaining_candidates)
            for mtime, fpath, is_protected in remaining_candidates:
                if is_protected:
                    continue
                if not low_disk and total_rem <= max_files:
                    break
                try:
                    if not os.path.islink(fpath):
                        os.remove(fpath)
                        stats["removed_logs"] += 1
                        total_rem -= 1
                except OSError:
                    continue

        return stats

    def append_to_disk_log(self, computer_name: str, lines: list):
        """Zapisuje nove linije loga u trajni lokalni fajl na disku uz retenciju starih logova i ENOSPC zaštitu."""
        if not self.live_logs_dir:
            return
        try:
            os.makedirs(self.live_logs_dir, exist_ok=True)
            real_live_dir = os.path.realpath(self.live_logs_dir)
            sanitized = sanitize_id(computer_name)
            date_str = datetime.now().strftime("%Y%m%d")
            log_file = os.path.join(self.live_logs_dir, f"servis_deploy_{sanitized}_{date_str}.log")
            if os.path.islink(log_file) or os.path.commonpath([real_live_dir, os.path.abspath(log_file)]) != real_live_dir:
                return
            with open(log_file, "a", encoding="utf-8") as f:
                for l in lines:
                    f.write(l.strip() + "\n")
            self._prune_old_disk_logs(time.time())
        except Exception as e:
            if is_enospc_error(e):
                self._prune_old_disk_logs(time.time(), force=True)
            self._log_disk_error_rate_limited("Neuspeh upisa loga na disk", e)

    def _extract_telemetry_sensors(self, payload: dict) -> dict:
        """
        Izdvaja i bezbedno normalizuje senzorska polja telemetrije iz payload-a:
        - cpu_percent (int/float)
        - cpu_temp (int/float)
        - ram_used (str ili float)
        - ram_total (str ili float)
        - ram_percent (int/float)
        - smart (dict sa senzorskim podacima diska: npr. Temperature, SsdHealth, Category)

        Ako polje nedostaje, nevalidno je ili je None, ignoriše se bez podizanja izuzetka.
        """
        extracted = {}
        if not isinstance(payload, dict):
            return extracted

        nested_sources = []
        if isinstance(payload.get("sensors"), dict):
            nested_sources.append(payload["sensors"])
        if isinstance(payload.get("tab_data"), dict):
            nested_sources.append(payload["tab_data"])
        if isinstance(payload.get("telemetry"), dict):
            nested_sources.append(payload["telemetry"])

        def _get_raw(keys: tuple):
            for k in keys:
                if k in payload and payload[k] is not None:
                    return payload[k]
            for src in nested_sources:
                for k in keys:
                    if k in src and src[k] is not None:
                        return src[k]
            return None

        # 1. cpu_percent (int/float)
        raw_cpu = _get_raw(("cpu_percent", "cpu_usage"))
        if raw_cpu is not None:
            if isinstance(raw_cpu, (int, float)) and not isinstance(raw_cpu, bool):
                extracted["cpu_percent"] = raw_cpu
            elif isinstance(raw_cpu, str):
                try:
                    c = raw_cpu.replace("%", "").strip()
                    val = float(c)
                    extracted["cpu_percent"] = int(val) if val.is_integer() else val
                except (ValueError, TypeError):
                    pass

        # 2. cpu_temp (int/float)
        raw_temp = _get_raw(("cpu_temp", "cpu_temperature", "temp", "temperature"))
        if raw_temp is not None:
            if isinstance(raw_temp, (int, float)) and not isinstance(raw_temp, bool):
                extracted["cpu_temp"] = raw_temp
            elif isinstance(raw_temp, str):
                try:
                    c = raw_temp.replace("°C", "").replace("°c", "").replace("°", "").replace("C", "").replace("c", "").strip()
                    val = float(c)
                    extracted["cpu_temp"] = int(val) if val.is_integer() else val
                except (ValueError, TypeError):
                    pass

        # 3. ram_used (str ili float)
        raw_ram_used = _get_raw(("ram_used", "memory_used"))
        if raw_ram_used is not None:
            if isinstance(raw_ram_used, (int, float)) and not isinstance(raw_ram_used, bool):
                extracted["ram_used"] = raw_ram_used
            elif isinstance(raw_ram_used, str) and raw_ram_used.strip():
                extracted["ram_used"] = raw_ram_used.strip()

        # 4. ram_total (str ili float)
        raw_ram_total = _get_raw(("ram_total", "memory_total"))
        if raw_ram_total is not None:
            if isinstance(raw_ram_total, (int, float)) and not isinstance(raw_ram_total, bool):
                extracted["ram_total"] = raw_ram_total
            elif isinstance(raw_ram_total, str) and raw_ram_total.strip():
                extracted["ram_total"] = raw_ram_total.strip()

        # 5. ram_percent (int/float)
        raw_ram_pct = _get_raw(("ram_percent", "memory_percent"))
        if raw_ram_pct is not None:
            if isinstance(raw_ram_pct, (int, float)) and not isinstance(raw_ram_pct, bool):
                extracted["ram_percent"] = raw_ram_pct
            elif isinstance(raw_ram_pct, str):
                try:
                    c = raw_ram_pct.replace("%", "").strip()
                    val = float(c)
                    extracted["ram_percent"] = int(val) if val.is_integer() else val
                except (ValueError, TypeError):
                    pass

        # 6. smart (dict sa senzorskim podacima diska)
        raw_smart = _get_raw(("smart", "disk_smart"))
        if raw_smart is not None and isinstance(raw_smart, dict):
            s_dict = dict(raw_smart)
            if "SsdHealth" in s_dict and "ssd_health" not in s_dict:
                s_dict["ssd_health"] = s_dict["SsdHealth"]
            elif "ssd_health" in s_dict and "SsdHealth" not in s_dict:
                s_dict["SsdHealth"] = s_dict["ssd_health"]

            if "Category" in s_dict and "category" not in s_dict:
                s_dict["category"] = s_dict["Category"]
            elif "category" in s_dict and "Category" not in s_dict:
                s_dict["Category"] = s_dict["category"]

            if "Temperature" in s_dict and "temperature" not in s_dict:
                s_dict["temperature"] = s_dict["Temperature"]
            elif "temperature" in s_dict and "Temperature" not in s_dict:
                s_dict["Temperature"] = s_dict["temperature"]

            extracted["smart"] = s_dict

        return extracted

    def update_fleet_heartbeat(self, payload: dict, client_ip: str = "") -> str:
        """Ažurira telemetriju i puls uređaja u floti (alias za record_heartbeat)."""
        return self.record_heartbeat(payload, client_ip)

    def record_heartbeat(self, payload: dict, client_ip: str = "") -> str:
        """Beleži puls uređaja sa podrškom za senzorska očitavanja."""
        if not isinstance(payload, dict):
            payload = {}

        comp_name = payload.get("computer_name") or "UNKNOWN-PC"
        dev_id = sanitize_id(comp_name)
        now = time.time()
        incoming_ip_val = payload.get("ip")
        incoming_network_val = payload.get("network") if isinstance(payload.get("network"), dict) else None
        effective_client_ip = "" if is_ignored_loopback_ip(client_ip) else str(client_ip).strip()
        payload["last_seen"] = now

        # Izdvajanje novih senzorskih polja
        sensors = self._extract_telemetry_sensors(payload)

        # Čišćenje payload-a od None vrednosti da ne bi prebrisale validne podatke
        clean_update = {k: v for k, v in payload.items() if v is not None}

        # Uklanjanje nevalidnih ili sirovih senzorskih polja iz clean_update,
        # kako prazni stringovi, boolean vrednosti ili malformed podaci
        # ne bi pregazili postojeću validnu telemetriju
        sensor_alias_fields = (
            "cpu_percent", "cpu_usage",
            "cpu_temp", "cpu_temperature", "temp", "temperature",
            "ram_used", "memory_used",
            "ram_total", "memory_total",
            "ram_percent", "memory_percent",
            "smart", "disk_smart",
        )
        for sf in sensor_alias_fields:
            if sf in clean_update and sf not in sensors:
                del clean_update[sf]

        clean_update.update(sensors)

        incoming_hw = extract_hw_from_payload(payload)
        canonical_sn = self._extract_canonical_serial(payload, incoming_hw)
        prev_host = str(payload.get("previous_hostname") or "").strip()
        install_sid = str(payload.get("install_session_id") or "").strip()
        incoming_autopilot = payload.get("autopilot") if isinstance(payload.get("autopilot"), dict) else None
        incoming_executed_cmds = payload.get("executed_commands") if isinstance(payload.get("executed_commands"), list) else None
        for reserved_k in ("hw", "autopilot", "executed_commands", "image_type", "wim_version", "ip", "network", "client_ip"):
            if reserved_k in clean_update:
                del clean_update[reserved_k]

        with self.fleet_lock:
            dev_id = self._resolve_device_key_locked(comp_name, canonical_sn=canonical_sn, previous_hostname=prev_host)
            if dev_id not in self.fleet_devices:
                self.fleet_devices[dev_id] = {
                    "computer_name": comp_name,
                    "device_id": payload.get("device_id") or dev_id,
                }
                print(f"[*] [NOVI RAČUNAR] Detektovan u servisu: {comp_name} ({effective_client_ip or client_ip})")
            existing_rec = self.fleet_devices[dev_id]
            if install_sid:
                self._handle_install_session_change_locked(dev_id, install_sid, comp_name=comp_name)

            incoming_phase_raw = payload.get("phase")
            try:
                incoming_phase = (
                    int(incoming_phase_raw)
                    if incoming_phase_raw is not None and not isinstance(incoming_phase_raw, bool)
                    else None
                )
            except (ValueError, TypeError):
                incoming_phase = None
            incoming_lbl = str(payload.get("status_label") or "").strip()
            if (
                self._is_terminal_device_record(existing_rec)
                and incoming_phase is not None
                and 1 <= incoming_phase < 6
                and incoming_lbl not in ("Zavrseno", "Završeno", "Servisiran (AGY)", "Kvar (AGY)")
            ):
                preserved_p4_apps = (
                    dict(existing_rec["apps"])
                    if incoming_phase >= 5 and isinstance(existing_rec.get("apps"), dict) and existing_rec.get("apps")
                    else None
                )
                self._reset_terminal_session_fields_locked(existing_rec)
                if preserved_p4_apps:
                    existing_rec["apps"] = preserved_p4_apps
                existing_rec["status_label"] = "Aktivno"
                if "status_label" not in clean_update or clean_update.get("status_label") in ("Zavrseno", "Završeno"):
                    clean_update["status_label"] = "Aktivno"

            # IMP-52: Zaštita od pregaza verifikovanih Faza 4 statusa aplikacija (OK/WARN/ERROR)
            # dolaznim WAIT/SKIPPED vrednostima nakon resume-a u Fazi 5+
            eff_phase = incoming_phase
            if eff_phase is None:
                try:
                    eff_phase = int(existing_rec.get("phase")) if existing_rec.get("phase") is not None else None
                except (ValueError, TypeError):
                    eff_phase = None
            if (
                isinstance(clean_update.get("apps"), dict)
                and isinstance(existing_rec.get("apps"), dict)
                and existing_rec["apps"]
            ):
                clean_update["apps"] = merge_app_statuses(existing_rec["apps"], clean_update["apps"])
                if eff_phase is not None and eff_phase >= 5:
                    _wait_skip_tokens = ("", "WAIT", "WAITING", "PENDING", "SKIP", "SKIPPED", "FALSE")
                    existing_has_real_status = any(
                        str(v or "").strip().upper() not in _wait_skip_tokens
                        for v in existing_rec["apps"].values()
                    )
                    incoming_only_wait_or_skip = all(
                        str(v or "").strip().upper() in _wait_skip_tokens
                        for v in (payload.get("apps") or {}).values()
                    ) if isinstance(payload.get("apps"), dict) else False
                    if existing_has_real_status and incoming_only_wait_or_skip and "apps_summary" in clean_update and existing_rec.get("apps_summary"):
                        del clean_update["apps_summary"]

            if not str(dev_id).upper().startswith("TK-") and str(existing_rec.get("computer_name", "")).upper().startswith("TK-"):
                clean_update["computer_name"] = existing_rec["computer_name"]
            elif str(dev_id).upper().startswith("TK-") and not str(comp_name).upper().startswith("TK-"):
                # Ne prepisuj kanonsko TK-* ime zaostalim DESKTOP-* heartbeat-om
                clean_update["computer_name"] = existing_rec.get("computer_name") or dev_id
            existing_hw = existing_rec.get("hw") if isinstance(existing_rec.get("hw"), dict) else {}
            merged_hw = merge_hw_dicts(existing_hw, incoming_hw)
            merged_img_type, merged_wim_ver = merge_image_profile(existing_rec, payload)
            merged_ap = merge_autopilot_status(
                existing_rec.get("autopilot"),
                incoming_autopilot,
                default_source="heartbeat",
            )
            existing_rec.update(clean_update)
            apply_device_ip_update(
                existing_rec,
                incoming_ip=incoming_ip_val,
                incoming_network=incoming_network_val,
                client_ip=client_ip,
            )
            existing_rec["image_type"] = merged_img_type
            existing_rec["wim_version"] = merged_wim_ver
            if merged_ap:
                existing_rec["autopilot"] = merged_ap
            if merged_hw:
                existing_rec["hw"] = merged_hw
                if is_placeholder_hw_value(existing_rec.get("serial_number")) and not is_placeholder_hw_value(merged_hw.get("serial")):
                    existing_rec["serial_number"] = merged_hw["serial"]

            eff_sn = canonical_sn or self._extract_canonical_serial(existing_rec, existing_rec.get("hw"))
            if (
                str(dev_id).upper().startswith("TK-")
                or str(comp_name).upper().startswith("TK-")
                or bool(eff_sn)
                or bool(effective_client_ip)
            ):
                self.cleanup_duplicate_devices_locked(
                    dev_id,
                    comp_name=comp_name,
                    serial_num=eff_sn,
                    client_ip=effective_client_ip,
                    previous_hostname=prev_host,
                )

        # IMP-102: Zabeleži potvrde izvršenih komandi poslate kroz heartbeat (van fleet_lock)
        if incoming_executed_cmds:
            for item in incoming_executed_cmds[:50]:
                try:
                    if isinstance(item, str) and item.strip():
                        self.record_command_ack(dev_id, item.strip(), status="ok")
                    elif isinstance(item, dict) and str(item.get("command_id") or "").strip():
                        self.record_command_ack(
                            dev_id,
                            command_id=str(item.get("command_id")).strip(),
                            action=str(item.get("action") or "").strip(),
                            status=str(item.get("status") or "ok").strip(),
                            detail=str(item.get("detail") or item.get("message") or "").strip(),
                            applied_at=item.get("applied_at") or item.get("executed_at"),
                        )
                except ValueError:
                    continue

        return dev_id

    def _collect_related_records_locked(
        self,
        dev_id: str,
        comp_name: str = "",
        serial_num: str = "",
        previous_hostname: str = "",
    ) -> list:
        """
        Vraća povezane zapise iz fleet_devices (po dev_id, sanitize_id(comp_name),
        serial_number, previous_hostname ili podudarnom computer_name) za spajanje memorisane telemetrije.
        Poziva se pod self.fleet_lock.
        """
        related = []
        seen_keys = set()
        candidates = [dev_id]
        if comp_name:
            candidates.append(sanitize_id(comp_name))
        if previous_hostname and not is_placeholder_hw_value(previous_hostname):
            prev_s = sanitize_id(previous_hostname)
            candidates.append(prev_s)
            if prev_s.upper() in self._alias_index:
                candidates.append(self._alias_index[prev_s.upper()])
        if serial_num and is_valid_canonical_serial(serial_num):
            sn_u = str(serial_num).strip().upper()
            if sn_u in self._serial_index:
                candidates.append(self._serial_index[sn_u])
        for cid in candidates:
            if cid and cid not in seen_keys and cid in self.fleet_devices:
                seen_keys.add(cid)
                related.append(self.fleet_devices[cid])
        target_cn = str(comp_name).strip().upper() if comp_name else ""
        target_prev = str(previous_hostname).strip().upper() if previous_hostname and not is_placeholder_hw_value(previous_hostname) else ""
        target_sn = str(serial_num).strip().upper() if serial_num and is_valid_canonical_serial(serial_num) else ""
        if target_cn or target_prev or target_sn:
            for k, rec in self.fleet_devices.items():
                if k in seen_keys or not isinstance(rec, dict):
                    continue
                rcn = str(rec.get("computer_name") or "").strip().upper()
                rsn = self._extract_canonical_serial(rec, rec.get("hw"))
                if (
                    (target_cn and rcn == target_cn)
                    or (target_prev and (rcn == target_prev or sanitize_id(k).upper() == sanitize_id(target_prev).upper()))
                    or (target_sn and rsn and rsn == target_sn)
                ):
                    seen_keys.add(k)
                    related.append(rec)
        return related

    def enrich_report_payload(self, dev_id: str, payload: dict, comp_name: str = "") -> dict:
        """
        Spaja završni report payload sa postojećim podacima u memoriji
        (hw, serial_number, chassis, apps, autopilot, hwtest, benchmark) kako se
        podaci iz heartbeat-a/sesije i Faze 5 ne bi izgubili.
        """
        enriched = dict(payload) if isinstance(payload, dict) else {}
        if "apps_summary" in enriched:
            enriched["apps_summary"] = _normalize_apps_summary(enriched.get("apps_summary"))
        effective_comp = comp_name or enriched.get("computer_name") or ""
        incoming_hw = extract_hw_from_payload(enriched)
        canonical_sn = self._extract_canonical_serial(enriched, incoming_hw)
        prev_host = str(enriched.get("previous_hostname") or "").strip()

        with self.fleet_lock:
            related = self._collect_related_records_locked(
                dev_id,
                effective_comp,
                serial_num=canonical_sn,
                previous_hostname=prev_host,
            )
            merged_hw = {}
            mem_serial = ""
            mem_chassis = ""
            mem_apps = {}
            mem_autopilot = {}
            mem_hwtest = None
            mem_benchmark = None
            mem_img_ctx = {}

            for rec in related:
                if not isinstance(rec, dict):
                    continue
                rec_hw = extract_hw_from_payload(rec)
                merged_hw = merge_hw_dicts(merged_hw, rec_hw)
                rep = rec.get("latest_report")
                if isinstance(rep, dict):
                    merged_hw = merge_hw_dicts(merged_hw, extract_hw_from_payload(rep))
                    if isinstance(rep.get("apps"), (dict, list)) and rep.get("apps"):
                        mem_apps = merge_app_statuses(mem_apps, rep.get("apps"))
                    if isinstance(rep.get("autopilot"), dict) and rep["autopilot"]:
                        mem_autopilot = merge_autopilot_status(mem_autopilot, rep["autopilot"])
                    if mem_hwtest is None and isinstance(rep.get("hwtest"), dict) and rep.get("hwtest"):
                        mem_hwtest = rep.get("hwtest")
                    if mem_benchmark is None and isinstance(rep.get("benchmark"), dict) and rep.get("benchmark"):
                        mem_benchmark = rep.get("benchmark")
                    r_img_t, r_wim_v, r_img_exp = extract_image_profile(rep)
                    if r_img_exp or r_wim_v != "unknown":
                        mt, mv = merge_image_profile(mem_img_ctx, rep)
                        mem_img_ctx = {"image_type": mt, "wim_version": mv}
                if is_placeholder_hw_value(mem_serial):
                    for s_cand in (rec.get("serial_number"), rec.get("serial"), rec_hw.get("serial")):
                        if not is_placeholder_hw_value(s_cand):
                            mem_serial = str(s_cand).strip()
                            break
                if is_placeholder_hw_value(mem_chassis) and not is_placeholder_hw_value(rec.get("chassis")):
                    mem_chassis = str(rec["chassis"]).strip()
                if isinstance(rec.get("apps"), (dict, list)) and rec["apps"]:
                    mem_apps = merge_app_statuses(mem_apps, rec["apps"])
                if isinstance(rec.get("autopilot"), dict) and rec["autopilot"]:
                    mem_autopilot = merge_autopilot_status(mem_autopilot, rec["autopilot"])
                if mem_hwtest is None and isinstance(rec.get("hwtest"), dict) and rec.get("hwtest"):
                    mem_hwtest = rec.get("hwtest")
                if mem_benchmark is None and isinstance(rec.get("benchmark"), dict) and rec.get("benchmark"):
                    mem_benchmark = rec.get("benchmark")
                rec_img_t, rec_wim_v, rec_img_exp = extract_image_profile(rec)
                if rec_img_exp or rec_wim_v != "unknown":
                    mt, mv = merge_image_profile(mem_img_ctx, rec)
                    mem_img_ctx = {"image_type": mt, "wim_version": mv}

        merged_hw = merge_hw_dicts(merged_hw, incoming_hw)
        if merged_hw:
            enriched["hw"] = merged_hw

        cur_serial = enriched.get("serial_number") or enriched.get("serial")
        if is_placeholder_hw_value(cur_serial):
            if not is_placeholder_hw_value(merged_hw.get("serial")):
                enriched["serial_number"] = str(merged_hw["serial"]).strip()
            elif not is_placeholder_hw_value(mem_serial):
                enriched["serial_number"] = mem_serial

        if is_placeholder_hw_value(enriched.get("chassis")) and not is_placeholder_hw_value(mem_chassis):
            enriched["chassis"] = mem_chassis

        if mem_apps:
            enriched["apps"] = merge_app_statuses(mem_apps, enriched.get("apps"))

        merged_ap = merge_autopilot_status(mem_autopilot, enriched.get("autopilot"), default_source="report")
        if merged_ap:
            enriched["autopilot"] = merged_ap

        final_img_type, final_wim_ver = merge_image_profile(mem_img_ctx, enriched)
        enriched["image_type"] = final_img_type
        if final_wim_ver != "unknown" or "wim_version" in enriched:
            enriched["wim_version"] = final_wim_ver

        if (not enriched.get("hwtest")) and mem_hwtest:
            enriched["hwtest"] = mem_hwtest

        if (not enriched.get("benchmark")) and mem_benchmark:
            enriched["benchmark"] = mem_benchmark

        if not str(enriched.get("install_session_id") or "").strip():
            with self.fleet_lock:
                for rec in self._collect_related_records_locked(
                    dev_id,
                    effective_comp,
                    serial_num=canonical_sn,
                    previous_hostname=prev_host,
                ):
                    if isinstance(rec, dict) and str(rec.get("install_session_id") or "").strip():
                        enriched["install_session_id"] = str(rec["install_session_id"]).strip()
                        break

        return enriched

    def cleanup_duplicate_devices_locked(
        self,
        canonical_id: str,
        comp_name: str = "",
        serial_num: str = "",
        client_ip: str = "",
        previous_hostname: str = "",
    ) -> None:
        """
        Uklanja privremeni pred-OEM / siroče zapis (npr. DESKTOP-* / W-AAD-* u Fazi 1/2+)
        kada stigne zapis za isti računar / serijski broj / previous_hostname / client_ip (pozvati pod fleet_lock).
        """
        if not canonical_id:
            return
        canon_rec = self.fleet_devices.get(canonical_id)
        if not isinstance(canon_rec, dict):
            return
        target_cn = str(comp_name or canon_rec.get("computer_name") or "").strip().upper()
        target_prev = str(previous_hostname or canon_rec.get("previous_hostname") or "").strip().upper()
        if is_placeholder_hw_value(target_prev):
            target_prev = ""
        target_prev_san = sanitize_id(target_prev).upper() if target_prev else ""
        target_sn = str(
            serial_num
            or canon_rec.get("serial_number")
            or self._extract_canonical_serial(canon_rec, canon_rec.get("hw"))
            or ""
        ).strip().upper()
        if is_placeholder_hw_value(target_sn):
            target_sn = ""
        target_ip = str(client_ip or canon_rec.get("client_ip") or "").strip()
        is_canon_tk = str(canonical_id).upper().startswith("TK-") or target_cn.startswith("TK-")

        to_remove = []
        for k, rec in list(self.fleet_devices.items()):
            if k == canonical_id or str(k).upper().startswith("TK-") or not isinstance(rec, dict):
                continue
            rcn = str(rec.get("computer_name") or "").strip().upper()
            rprev = str(rec.get("previous_hostname") or "").strip().upper()
            rsn = self._extract_canonical_serial(rec, rec.get("hw"))
            rip = str(rec.get("client_ip") or "").strip()
            rec_phase = rec.get("phase")
            is_phase_1_2 = rec_phase in (1, 2, "1", "2")

            sn_match = bool(target_sn and rsn and rsn == target_sn)
            cn_match = bool(is_canon_tk and target_cn and rcn == target_cn)
            prev_host_match = bool(
                target_prev
                and not (target_sn and rsn and rsn != target_sn)
                and (
                    rcn == target_prev
                    or sanitize_id(k).upper() == target_prev_san
                    or (rprev and rprev == target_prev)
                )
            )
            ip_match = False
            if (
                target_ip
                and rip
                and rip == target_ip
                and is_phase_1_2
                and not self._is_terminal_device_record(rec)
                and not (target_sn and rsn and rsn != target_sn)
            ):
                if (
                    target_ip not in ("127.0.0.1", "::1", "localhost")
                    or is_canon_tk
                    or str(k).upper().startswith(("DESKTOP-", "WIN-", "APCL-", "W-AAD-", "UNKNOWN"))
                ):
                    ip_match = True

            if sn_match or cn_match or prev_host_match or ip_match:
                to_remove.append(k)

        for k in to_remove:
            self._merge_device_records_into_locked(canonical_id, k)

    def record_logs(
        self,
        comp_name: str,
        lines: list,
        serial_number: str = None,
        install_session_id: str = None,
        previous_hostname: str = None,
    ) -> int:
        """Prihvata novu grupu linija loga, baferuje u memoriji, osvežava last_seen i obaveštava pretplatnike."""
        if not lines:
            return 0
        raw_id = sanitize_id(comp_name)
        canonical_sn = str(serial_number).strip().upper() if is_valid_canonical_serial(serial_number) else ""
        prev_host = str(previous_hostname or "").strip()
        install_sid = str(install_session_id or "").strip()

        with self.fleet_lock:
            dev_id = self._resolve_device_key_locked(comp_name, canonical_sn=canonical_sn, previous_hostname=prev_host)
            if dev_id in self.fleet_devices:
                rec = self.fleet_devices[dev_id]
                if install_sid:
                    self._handle_install_session_change_locked(dev_id, install_sid, comp_name=comp_name)
                if isinstance(rec, dict) and not self._is_terminal_device_record(rec):
                    rec["last_seen"] = time.time()
                    if canonical_sn and is_placeholder_hw_value(rec.get("serial_number")):
                        rec["serial_number"] = canonical_sn
            if dev_id not in self.fleet_logs:
                self.fleet_logs[dev_id] = []
            self.fleet_logs[dev_id].extend(lines)
            if dev_id in self.fleet_devices and isinstance(self.fleet_devices[dev_id], dict):
                self.fleet_devices[dev_id].pop("_session_logs_cleared", None)
            if len(self.fleet_logs[dev_id]) > 5000:
                self.fleet_logs[dev_id] = self.fleet_logs[dev_id][-5000:]

            notified_subs = set()
            for sub_key in (dev_id, raw_id):
                if sub_key and sub_key in self.fleet_subscribers:
                    for sub_q, sub_lock in self.fleet_subscribers[sub_key]:
                        sub_ident = id(sub_q)
                        if sub_ident in notified_subs:
                            continue
                        notified_subs.add(sub_ident)
                        with sub_lock:
                            sub_q.extend(lines)
                            sub_lock.notify_all()

        self.append_to_disk_log(dev_id or comp_name, lines)
        return len(lines)

    def record_lifecycle_start(self, payload: dict, client_ip: str) -> str:
        """Obrada STARTED događaja životnog ciklusa."""
        if not isinstance(payload, dict):
            payload = {}
        comp_name = payload.get("computer_name") or "UNKNOWN-PC"
        now = time.time()
        incoming_hw = extract_hw_from_payload(payload)
        canonical_sn = self._extract_canonical_serial(payload, incoming_hw)
        prev_host = str(payload.get("previous_hostname") or "").strip()
        install_sid = str(payload.get("install_session_id") or "").strip()

        with self.fleet_lock:
            dev_id = self._resolve_device_key_locked(comp_name, canonical_sn=canonical_sn, previous_hostname=prev_host)
            if dev_id not in self.fleet_devices:
                self.fleet_devices[dev_id] = {}
            rec = self.fleet_devices[dev_id]
            if install_sid:
                self._handle_install_session_change_locked(dev_id, install_sid, comp_name=comp_name)
            if self._is_terminal_device_record(rec):
                self._reset_terminal_session_fields_locked(rec)

            effective_comp_name = (
                rec.get("computer_name") or dev_id
                if str(dev_id).upper().startswith("TK-")
                and not str(comp_name).upper().startswith("TK-")
                and str(rec.get("computer_name", "")).upper().startswith("TK-")
                else comp_name
            )
            existing_hw = rec.get("hw") if isinstance(rec.get("hw"), dict) else {}
            merged_hw = merge_hw_dicts(existing_hw, incoming_hw)
            merged_ap = merge_autopilot_status(rec.get("autopilot"), payload.get("autopilot"), default_source="lifecycle_start")
            merged_img_type, merged_wim_ver = merge_image_profile(rec, payload)
            rec.update({
                "computer_name": effective_comp_name,
                "status_label": "Aktivno",
                "phase": 1,
                "image_type": merged_img_type,
                "wim_version": merged_wim_ver,
                "hw": merged_hw,
                "started_at": payload.get("timestamp", datetime.now().isoformat()),
                "last_seen": now,
            })
            apply_device_ip_update(
                rec,
                incoming_ip=payload.get("ip"),
                incoming_network=payload.get("network") if isinstance(payload.get("network"), dict) else None,
                client_ip=client_ip,
            )
            if merged_ap:
                rec["autopilot"] = merged_ap
            elif "autopilot" not in rec:
                rec["autopilot"] = {}
            if is_placeholder_hw_value(rec.get("serial_number")) and not is_placeholder_hw_value(merged_hw.get("serial")):
                rec["serial_number"] = merged_hw["serial"]
            sensors = self._extract_telemetry_sensors(payload)
            if sensors:
                rec.update(sensors)

            eff_sn = canonical_sn or self._extract_canonical_serial(rec, rec.get("hw"))
            eff_start_ip = "" if is_ignored_loopback_ip(client_ip) else str(client_ip).strip()
            if (
                str(dev_id).upper().startswith("TK-")
                or str(comp_name).upper().startswith("TK-")
                or bool(eff_sn)
                or bool(eff_start_ip)
            ):
                self.cleanup_duplicate_devices_locked(
                    dev_id,
                    comp_name=effective_comp_name,
                    serial_num=eff_sn,
                    client_ip=eff_start_ip,
                    previous_hostname=prev_host,
                )

        return dev_id

    @staticmethod
    def _report_completeness(rep: dict) -> tuple:
        if not isinstance(rep, dict):
            return (0, 0, 0, 0)
        has_hwtest = 1 if isinstance(rep.get("hwtest"), dict) and rep.get("hwtest") else 0
        has_bm = 1 if isinstance(rep.get("benchmark"), dict) and rep.get("benchmark") else 0
        apps_val = rep.get("apps")
        has_apps = 1 if (isinstance(apps_val, dict) and len(apps_val) > 0) or (isinstance(apps_val, list) and len(apps_val) > 0) else 0
        dur = _parse_duration_seconds(rep.get("duration_seconds") or rep.get("duration"))
        return (has_hwtest + has_bm + has_apps, has_hwtest, has_bm, dur)

    @staticmethod
    def _merge_reports_in_memory(existing_rep: dict, incoming_rep: dict) -> dict:
        return merge_report_payloads(existing_rep, incoming_rep)

    def record_lifecycle_complete(self, payload: dict, client_ip: str) -> str:
        """Obrada COMPLETED događaja životnog ciklusa i atomično arhiviranje kartona."""
        if not isinstance(payload, dict):
            payload = {}
        comp_name = payload.get("computer_name") or "UNKNOWN-PC"
        incoming_hw = extract_hw_from_payload(payload)
        canonical_sn = self._extract_canonical_serial(payload, incoming_hw)
        prev_host = str(payload.get("previous_hostname") or "").strip()

        with self.fleet_lock:
            dev_id = self._resolve_device_key_locked(comp_name, canonical_sn=canonical_sn, previous_hostname=prev_host)

        # IMP-94b: Parcijalni HwTest payload iz Faze 5 ne sme kreirati ili pregaziti završni karton!
        if is_partial_hwtest_payload(payload):
            with self.fleet_lock:
                if dev_id not in self.fleet_devices:
                    self.fleet_devices[dev_id] = {"computer_name": comp_name}
                rec = self.fleet_devices[dev_id]
                apply_device_ip_update(
                    rec,
                    incoming_ip=payload.get("ip"),
                    incoming_network=payload.get("network") if isinstance(payload.get("network"), dict) else None,
                    client_ip=client_ip,
                )
                if isinstance(payload.get("hwtest"), dict) and payload["hwtest"]:
                    rec["hwtest"] = payload["hwtest"]
                if payload.get("manual_driver_bypass") is True:
                    rec["manual_driver_bypass"] = True
                if payload.get("driver_gate_emergency_override_reason"):
                    rec["driver_gate_emergency_override_reason"] = str(payload["driver_gate_emergency_override_reason"]).strip()
                if incoming_hw:
                    existing_hw = rec.get("hw") if isinstance(rec.get("hw"), dict) else {}
                    rec["hw"] = merge_hw_dicts(existing_hw, incoming_hw)
                if canonical_sn and is_placeholder_hw_value(rec.get("serial_number")):
                    rec["serial_number"] = canonical_sn
                rec["last_seen"] = time.time()
                self.cleanup_duplicate_devices_locked(
                    dev_id,
                    comp_name=comp_name,
                    serial_num=canonical_sn,
                    client_ip="" if is_ignored_loopback_ip(client_ip) else str(client_ip).strip(),
                    previous_hostname=prev_host,
                )
            return dev_id

        enriched_payload = self.enrich_report_payload(dev_id, payload, comp_name=comp_name)

        duration_formatted = enriched_payload.get("duration_formatted") or "N/A"
        duration_seconds = _parse_duration_seconds(enriched_payload.get("duration_seconds"))
        if duration_seconds <= 0 and enriched_payload.get("duration"):
            parsed_dur = _parse_duration_seconds(enriched_payload.get("duration"))
            if parsed_dur > 0:
                duration_seconds = parsed_dur
                enriched_payload["duration_seconds"] = duration_seconds
                if not duration_formatted or duration_formatted == "N/A":
                    duration_formatted = f"{duration_seconds // 60}m {duration_seconds % 60:02d}s"
                    enriched_payload["duration_formatted"] = duration_formatted

        now_ts = time.time()
        skip_disk_write = False
        install_sid = str(enriched_payload.get("install_session_id") or "").strip()

        with self.fleet_lock:
            if dev_id not in self.fleet_devices:
                self.fleet_devices[dev_id] = {"computer_name": comp_name}
            rec = self.fleet_devices[dev_id]
            apply_device_ip_update(
                rec,
                incoming_ip=enriched_payload.get("ip"),
                incoming_network=enriched_payload.get("network") if isinstance(enriched_payload.get("network"), dict) else None,
                client_ip=client_ip,
            )
            if install_sid:
                self._handle_install_session_change_locked(dev_id, install_sid, comp_name=comp_name)

            existing_rep = rec.get("latest_report")
            last_saved_ts = float(rec.get("_last_report_saved_ts") or 0.0)
            if last_saved_ts <= 0.0 and isinstance(existing_rep, dict) and existing_rep:
                rep_file = rec.get("latest_report_file")
                if rep_file and os.path.isfile(rep_file):
                    try:
                        last_saved_ts = os.path.getmtime(rep_file)
                    except OSError:
                        last_saved_ts = 0.0

            if (
                isinstance(existing_rep, dict)
                and existing_rep
                and last_saved_ts > 0.0
                and (now_ts - last_saved_ts) <= 45.0
            ):
                existing_rep_sid = str(existing_rep.get("install_session_id") or "").strip()
                if not (install_sid and existing_rep_sid and install_sid.lower() != existing_rep_sid.lower()):
                    ex_comp = self._report_completeness(existing_rep)
                    in_comp = self._report_completeness(enriched_payload)
                    if ex_comp[0] > 0 and ex_comp[1] >= in_comp[1] and ex_comp[2] >= in_comp[2] and ex_comp[0] >= in_comp[0]:
                        skip_disk_write = True
                        enriched_payload = merge_session_report_payloads(existing_rep, enriched_payload)

            effective_comp_name = (
                rec.get("computer_name") or dev_id
                if str(dev_id).upper().startswith("TK-")
                and not str(comp_name).upper().startswith("TK-")
                and str(rec.get("computer_name", "")).upper().startswith("TK-")
                else comp_name
            )
            apps = enriched_payload.get("apps", {})
            system_summary = enriched_payload.get("system_summary", {})
            merged_hw = enriched_payload.get("hw", {}) if isinstance(enriched_payload.get("hw"), dict) else {}
            duration_seconds = _parse_duration_seconds(enriched_payload.get("duration_seconds")) or duration_seconds
            duration_formatted = enriched_payload.get("duration_formatted") or duration_formatted

            rec.update({
                "computer_name": effective_comp_name,
                "status_label": "Zavrseno",
                "phase": 6,
                "worker_progress": 100,
                "duration_formatted": duration_formatted,
                "duration_seconds": duration_seconds,
                "apps": apps,
                "system_summary": system_summary,
                "completed_at": enriched_payload.get("timestamp") or rec.get("completed_at") or datetime.now().isoformat(),
                "last_seen": now_ts,
            })
            rec.update(diagnostics_contract(enriched_payload))
            if rec["diagnostics_status"] == "THERMAL_CRITICAL":
                rec["status_label"] = "NEEDS_ATTENTION"
            merged_ap = merge_autopilot_status(rec.get("autopilot"), enriched_payload.get("autopilot"), default_source="report")
            if merged_ap:
                rec["autopilot"] = merged_ap
                enriched_payload["autopilot"] = merged_ap
            merged_img_type, merged_wim_ver = merge_image_profile(rec, enriched_payload)
            rec["image_type"] = merged_img_type
            rec["wim_version"] = merged_wim_ver
            enriched_payload["image_type"] = merged_img_type
            if merged_wim_ver != "unknown" or "wim_version" in enriched_payload:
                enriched_payload["wim_version"] = merged_wim_ver
            if "benchmark" in enriched_payload and isinstance(enriched_payload["benchmark"], dict):
                rec["benchmark"] = enriched_payload["benchmark"]
            if "hwtest" in enriched_payload and isinstance(enriched_payload["hwtest"], dict):
                rec["hwtest"] = enriched_payload["hwtest"]
            if merged_hw:
                rec["hw"] = merged_hw
            if not is_placeholder_hw_value(enriched_payload.get("serial_number")):
                rec["serial_number"] = enriched_payload["serial_number"]
            if not is_placeholder_hw_value(enriched_payload.get("chassis")):
                rec["chassis"] = enriched_payload["chassis"]
            if install_sid:
                rec["install_session_id"] = install_sid
            sensors = self._extract_telemetry_sensors(enriched_payload)
            if sensors:
                rec.update(sensors)
            if skip_disk_write:
                rec["latest_report"] = enriched_payload
            self.cleanup_duplicate_devices_locked(
                dev_id,
                comp_name=effective_comp_name,
                serial_num=enriched_payload.get("serial_number", ""),
                client_ip="" if is_ignored_loopback_ip(client_ip) else str(client_ip).strip(),
                previous_hostname=prev_host,
            )

        if self.reports_dir:
            try:
                os.makedirs(self.reports_dir, exist_ok=True)
                with REPORT_SESSION_LOCK:
                    existing_session_matches = (
                        find_existing_session_reports(self.reports_dir, install_sid)
                        if install_sid
                        else []
                    )
                    if existing_session_matches:
                        # IMP-131: Pronađen kanonski karton za isti install_session_id —
                        # merge-uj i atomski ažuriraj TAJ ISTI fajl (bez kreiranja novog report_*.json).
                        _, canon_fp, _, _ = existing_session_matches[0]
                        base_disk_data = {}
                        for _, _, m_data, _ in reversed(existing_session_matches):
                            base_disk_data = merge_session_report_payloads(base_disk_data, m_data) if base_disk_data else dict(m_data)
                        final_payload = merge_session_report_payloads(base_disk_data, enriched_payload)
                        final_payload = finalize_session_report_payload(final_payload)
                        _atomic_write_json(canon_fp, final_payload)
                        md_fp = canon_fp[:-5] + ".md"
                        if os.path.isfile(md_fp):
                            _atomic_write_text(md_fp, generate_markdown_report(final_payload))
                        with self.fleet_lock:
                            dev_rec = self.fleet_devices.get(dev_id)
                            if isinstance(dev_rec, dict):
                                dev_rec["latest_report_file"] = canon_fp
                                dev_rec["latest_report"] = final_payload
                                dev_rec["_last_report_saved_ts"] = time.time()
                                if final_payload.get("duration_seconds"):
                                    dev_rec["duration_seconds"] = final_payload["duration_seconds"]
                                if final_payload.get("duration_formatted"):
                                    dev_rec["duration_formatted"] = final_payload["duration_formatted"]
                                if isinstance(final_payload.get("handover_ready"), bool):
                                    dev_rec["handover_ready"] = final_payload["handover_ready"]
                                if isinstance(final_payload.get("hwtest"), dict) and final_payload["hwtest"]:
                                    dev_rec["hwtest"] = final_payload["hwtest"]
                                if isinstance(final_payload.get("benchmark"), dict) and final_payload["benchmark"]:
                                    dev_rec["benchmark"] = final_payload["benchmark"]
                                if isinstance(final_payload.get("autopilot"), dict) and final_payload["autopilot"]:
                                    dev_rec["autopilot"] = final_payload["autopilot"]
                    elif not skip_disk_write:
                        target_id = enriched_payload.get("serial_number") or comp_name
                        date_str = datetime.now().strftime("%Y%m%d_%H%M%S")
                        report_filename = f"report_{sanitize_id(target_id)}_{date_str}.json"
                        report_filepath = os.path.join(self.reports_dir, report_filename)
                        final_payload = finalize_session_report_payload(enriched_payload)
                        _atomic_write_json(report_filepath, final_payload)
                        with self.fleet_lock:
                            dev_rec = self.fleet_devices.get(dev_id)
                            if isinstance(dev_rec, dict):
                                dev_rec["latest_report_file"] = report_filepath
                                dev_rec["latest_report"] = final_payload
                                dev_rec["_last_report_saved_ts"] = time.time()
            except Exception as e:
                if is_enospc_error(e):
                    self._prune_old_disk_logs(time.time(), force=True)
                self._log_disk_error_rate_limited("Neuspeh čuvanja servisnog kartona na disk", e)
        elif not self.reports_dir and not skip_disk_write:
            with self.fleet_lock:
                dev_rec = self.fleet_devices.get(dev_id)
                if isinstance(dev_rec, dict):
                    dev_rec["latest_report"] = enriched_payload
                    dev_rec["_has_in_memory_report"] = True
                    dev_rec["_last_report_saved_ts"] = time.time()

        return dev_id

    def record_session_state(self, session_id: str, payload: dict, client_ip: str) -> dict:
        """Obrada stanja GUI sesije i slanje SSE pretplatnicima."""
        now = time.time()
        comp_name = payload.get("computer_name") or session_id
        phase = payload.get("phase", 1)
        sub_phase = payload.get("sub_phase", "")
        progress = payload.get("progress_percent", 0)
        status_msg = payload.get("status_message", "")
        is_paused = payload.get("is_paused", False)
        usb_free = bool(payload.get("usb_free", False) or payload.get("usb_can_be_removed", False))
        tab_data = payload.get("tab_data") or {}
        model_info = payload.get("model_info", "") or payload.get("device_model", "")
        smart_data = tab_data.get("smart") if isinstance(tab_data, dict) else {}
        if not isinstance(smart_data, dict):
            smart_data = {}
        ssd_pct = payload.get("ssd_health_percent") or smart_data.get("health_percent") or smart_data.get("percent") or 0
        ssd_cat = payload.get("ssd_health_category") or smart_data.get("category") or "HEALTHY"

        incoming_hw = extract_hw_from_payload(payload)
        canonical_sn = self._extract_canonical_serial(payload, incoming_hw)
        prev_host = str(payload.get("previous_hostname") or "").strip()

        eff_sess_ip = "" if is_ignored_loopback_ip(client_ip) else str(client_ip).strip()
        session_record = {
            "session_id": session_id,
            "computer_name": comp_name,
            "previous_hostname": prev_host,
            "serial_number": canonical_sn,
            "device_model": model_info,
            "client_ip": eff_sess_ip,
            "last_seen": now,
            "updated_at": datetime.now().isoformat(),
            "phase": phase,
            "sub_phase": sub_phase,
            "progress_percent": progress,
            "status_message": status_msg,
            "status": "PAUSED" if is_paused else str(payload.get("deployment_status") or payload.get("status") or "ACTIVE").upper(),
            "status_label": "Pauzirano" if is_paused else ("Zavrseno" if str(payload.get("deployment_status") or payload.get("status") or "").upper() in ("DONE", "READY", "COMPLETED", "SUCCESS") else "Aktivno"),
            "is_stale": False,
            "is_paused": is_paused,
            "usb_free": usb_free,
            "usb_can_be_removed": usb_free,
            "ssd_health_percent": ssd_pct,
            "ssd_health_category": ssd_cat,
            "model_info": model_info,
            "tab_data": tab_data,
            "state": payload,
        }

        prev_host_upper = prev_host.upper() if prev_host and not is_placeholder_hw_value(prev_host) else ""
        with self.session_lock:
            stale_cutoff = now - 86400.0
            for old_sid in [
                sid for sid, srec in self.fleet_sessions.items()
                if sid != session_id and (now - float(srec.get("last_seen", now) or now)) > 86400.0
            ]:
                self.fleet_sessions.pop(old_sid, None)

            # IMP-72: Spoji aktivnu sesiju istog uređaja po serial_number ili previous_hostname (W-AAD-* -> TK-LAPTOP-<SN>)
            if canonical_sn or prev_host_upper:
                dup_sids = []
                for old_sid, srec in list(self.fleet_sessions.items()):
                    if old_sid == session_id or not isinstance(srec, dict):
                        continue
                    old_sn = str(srec.get("serial_number") or "").strip().upper()
                    old_cn = str(srec.get("computer_name") or "").strip().upper()
                    if canonical_sn and old_sn and old_sn != canonical_sn:
                        continue
                    sn_hit = bool(canonical_sn and old_sn and old_sn == canonical_sn)
                    prev_hit = bool(prev_host_upper and (old_cn == prev_host_upper or str(old_sid).strip().upper() == prev_host_upper))
                    if sn_hit or prev_hit:
                        dup_sids.append(old_sid)
                for old_sid in dup_sids:
                    self.fleet_sessions.pop(old_sid, None)
                    old_subs = self.session_subscribers.pop(old_sid, None)
                    if old_subs:
                        self.session_subscribers.setdefault(session_id, []).extend(old_subs)

            self.fleet_sessions[session_id] = session_record
            if session_id in self.session_subscribers:
                for sub_q, sub_lock in self.session_subscribers[session_id]:
                    with sub_lock:
                        sub_q.append(dict(session_record))
                        sub_lock.notify_all()

        with self.fleet_lock:
            dev_id = self._resolve_device_key_locked(comp_name, canonical_sn=canonical_sn, previous_hostname=prev_host)
            if dev_id not in self.fleet_devices:
                self.fleet_devices[dev_id] = {"computer_name": comp_name}
            effective_comp_name = (
                self.fleet_devices[dev_id].get("computer_name")
                if str(dev_id).upper().startswith("TK-") and not str(comp_name).upper().startswith("TK-")
                else comp_name
            )
            self.fleet_devices[dev_id].update({
                "computer_name": effective_comp_name,
                "last_seen": now,
                "phase": phase,
                "sub_phase": sub_phase,
                "worker_progress": progress,
                "live_status": status_msg or sub_phase or f"Faza {phase}",
                "session_id": session_id,
                "is_paused": is_paused,
                "usb_free": usb_free,
            })
            sess_net = payload.get("network") if isinstance(payload.get("network"), dict) else (
                tab_data.get("network") if isinstance(tab_data, dict) and isinstance(tab_data.get("network"), dict) else None
            )
            apply_device_ip_update(
                self.fleet_devices[dev_id],
                incoming_ip=payload.get("ip"),
                incoming_network=sess_net,
                client_ip=client_ip,
            )
            if canonical_sn and is_placeholder_hw_value(self.fleet_devices[dev_id].get("serial_number")):
                self.fleet_devices[dev_id]["serial_number"] = canonical_sn
            if prev_host:
                self.fleet_devices[dev_id]["previous_hostname"] = prev_host
            if canonical_sn or prev_host:
                self.cleanup_duplicate_devices_locked(
                    dev_id,
                    comp_name=effective_comp_name,
                    serial_num=canonical_sn,
                    client_ip=eff_sess_ip,
                    previous_hostname=prev_host,
                )
            if tab_data and isinstance(tab_data, dict):
                self.fleet_devices[dev_id]["tab_data"] = tab_data
                if "smart" in tab_data:
                    self.fleet_devices[dev_id]["smart"] = tab_data["smart"]
                if "hw" in tab_data and isinstance(tab_data["hw"], dict):
                    existing_hw = self.fleet_devices[dev_id].get("hw") if isinstance(self.fleet_devices[dev_id].get("hw"), dict) else {}
                    self.fleet_devices[dev_id]["hw"] = merge_hw_dicts(existing_hw, tab_data["hw"])
                if "warranty" in tab_data and isinstance(tab_data["warranty"], dict):
                    self.fleet_devices[dev_id]["warranty"] = tab_data["warranty"]
            if "warranty" in payload and isinstance(payload["warranty"], dict):
                self.fleet_devices[dev_id]["warranty"] = payload["warranty"]
            sess_ap = payload.get("autopilot") if isinstance(payload.get("autopilot"), dict) else (
                tab_data.get("autopilot") if isinstance(tab_data, dict) and isinstance(tab_data.get("autopilot"), dict) else None
            )
            if sess_ap:
                merged_sess_ap = merge_autopilot_status(self.fleet_devices[dev_id].get("autopilot"), sess_ap, default_source="session_state")
                if merged_sess_ap:
                    self.fleet_devices[dev_id]["autopilot"] = merged_sess_ap
            if any(k in payload for k in ("image_type", "wim_version", "run_meta", "image_profile")):
                s_img_t, s_wim_v = merge_image_profile(self.fleet_devices[dev_id], payload)
                self.fleet_devices[dev_id]["image_type"] = s_img_t
                self.fleet_devices[dev_id]["wim_version"] = s_wim_v
            if model_info and not is_placeholder_hw_value(model_info):
                existing_hw = self.fleet_devices[dev_id].get("hw") if isinstance(self.fleet_devices[dev_id].get("hw"), dict) else {}
                self.fleet_devices[dev_id]["hw"] = merge_hw_dicts(existing_hw, {"model": model_info})
            session_sensors = self._extract_telemetry_sensors(payload)
            if session_sensors:
                self.fleet_devices[dev_id].update(session_sensors)

        return session_record

    def store_screen_frame(self, device_id: str, frame_bytes: bytes, client_ts: float = None) -> bool:
        """
        Čuva najnoviji binarni frejm ekrana za dati uređaj u memorijskom baferu.
        Thread-safe, automatski beleži veličinu i vremensku oznaku (client_ts ili server time.time()).
        """
        if not device_id or not isinstance(frame_bytes, (bytes, bytearray)):
            return False
        if len(frame_bytes) == 0:
            return False

        dev_id = sanitize_id(device_id)
        now = time.time()
        try:
            ts = float(client_ts) if client_ts is not None else now
        except (ValueError, TypeError):
            ts = now

        frame_data = {
            "frame": bytes(frame_bytes),
            "size": len(frame_bytes),
            "timestamp": ts,
        }

        with self.screen_lock:
            # 1. TTL eviction za istekle frejmove (zaštita memorije za dugotrajne sesije)
            if self.screen_frame_ttl_sec > 0:
                for old_k, old_entry in list(self.screen_frames.items()):
                    if old_k != dev_id and (now - float(old_entry.get("timestamp", 0.0) or 0.0)) > self.screen_frame_ttl_sec:
                        self.screen_frames.pop(old_k, None)

            self.screen_frames[dev_id] = frame_data

            # 2. Globalni memorijski limit nad svim keširanim frejmovima
            if self.max_screen_frames_bytes > 0:
                total_bytes = sum(int(v.get("size", 0) or 0) for v in self.screen_frames.values())
                if total_bytes > self.max_screen_frames_bytes:
                    by_age = sorted(
                        [(k, v) for k, v in self.screen_frames.items() if k != dev_id],
                        key=lambda kv: float(kv[1].get("timestamp", 0.0) or 0.0),
                    )
                    for evict_k, evict_v in by_age:
                        if total_bytes <= self.max_screen_frames_bytes:
                            break
                        self.screen_frames.pop(evict_k, None)
                        total_bytes -= int(evict_v.get("size", 0) or 0)

        with self.fleet_lock:
            if dev_id in self.fleet_devices:
                self.fleet_devices[dev_id]["has_screen_stream"] = True

        return True

    def get_screen_frame(self, device_id: str, max_age_seconds: float = 5.0) -> tuple[bytes, float] | None:
        """
        Dohvata najnoviji binarni frejm ekrana za dati uređaj ako nije stariji od max_age_seconds.
        Vraća (frame_bytes, timestamp) ili None ako je frejm istekao ili ne postoji.
        """
        if not device_id:
            return None

        dev_id = sanitize_id(device_id)
        now = time.time()

        with self.screen_lock:
            entry = self.screen_frames.get(dev_id)
            if entry is None and device_id in self.screen_frames:
                entry = self.screen_frames.get(device_id)

            if not entry:
                return None

            frame_ts = entry.get("timestamp", 0.0)
            age = now - frame_ts

            if max_age_seconds is not None and age > max_age_seconds:
                return None

            return (entry["frame"], frame_ts)

    def has_active_screen_stream(self, device_id: str, max_age_seconds: float = 5.0) -> bool:
        """Proverava da li uređaj ima aktivan i svež strim ekrana."""
        return self.get_screen_frame(device_id, max_age_seconds=max_age_seconds) is not None

    def get_devices_summary(self) -> dict:
        """Vraća mapu svih uređaja sa izračunatim statusima i senzorskom telemetrijom."""
        now = time.time()
        active_streams = set()
        with self.screen_lock:
            for did, f_info in self.screen_frames.items():
                if (now - f_info.get("timestamp", 0.0)) <= 5.0:
                    active_streams.add(did)

        out = {}
        with self.fleet_lock:
            for k, d in self.fleet_devices.items():
                sec_ago = int(now - d.get("last_seen", now))
                phase = d.get("phase", 1)
                is_online = (sec_ago <= 20)

                status_lbl = "Aktivno"
                if d.get("diagnostics_status") == "THERMAL_CRITICAL" or str(d.get("deployment_status", "")).upper() == "NEEDS_ATTENTION" or d.get("status_label") == "NEEDS_ATTENTION":
                    status_lbl = "NEEDS_ATTENTION"
                elif d.get("status_label") in ("Servisiran (AGY)", "Kvar (AGY)") or "AGY" in str(d.get("status_label", "")):
                    status_lbl = d.get("status_label")
                elif d.get("status_label") == "Zavrseno" or str(d.get("deployment_status") or d.get("status") or "").upper() in ("DONE", "READY", "COMPLETED", "SUCCESS"):
                    status_lbl = "Zavrseno"
                elif not is_online:
                    reboot_text = " ".join(
                        str(d.get(fld) or "")
                        for fld in (
                            "current_step", "current_step_title", "step", "step_title",
                            "status_label", "message", "live_status", "sub_phase",
                            "status_message", "phase_name",
                        )
                    ).lower()
                    is_interim_reboot = (
                        (phase in (2, "2"))
                        or (
                            phase in (3, "3")
                            and (
                                bool(d.get("interim_reboot"))
                                or bool(d.get("reboot_pending"))
                                or "restart" in reboot_text
                                or "reboot" in reboot_text
                            )
                        )
                        or (
                            phase in (5, "5")
                            and (
                                bool(d.get("interim_reboot"))
                                or bool(d.get("reboot_pending"))
                                or "uefi" in reboot_text
                                or "restartujem" in reboot_text
                                or "restart" in reboot_text
                                or "reboot" in reboot_text
                            )
                        )
                    )
                    if is_interim_reboot and sec_ago <= 720:
                        status_lbl = "Restart u toku"
                    else:
                        status_lbl = "Offline"
                elif d.get("has_errors"):
                    status_lbl = "Upozorenje"

                d_copy = dict(d)
                # IMP-123: Ne izlaži loopback IP (127.0.0.1 / ::1 / 0.0.0.0) na Dashboardu
                if isinstance(d_copy.get("network"), dict):
                    d_copy["network"] = merge_device_network_dict(d_copy["network"], None)
                if is_ignored_loopback_ip(d_copy.get("ip")):
                    net_ip = (d_copy.get("network") or {}).get("ip") if isinstance(d_copy.get("network"), dict) else ""
                    if not is_ignored_loopback_ip(net_ip):
                        d_copy["ip"] = str(net_ip).strip()
                    else:
                        d_copy.pop("ip", None)
                if is_ignored_loopback_ip(d_copy.get("client_ip")):
                    fallback_ip = d_copy.get("ip") or ((d_copy.get("network") or {}).get("ip") if isinstance(d_copy.get("network"), dict) else "")
                    d_copy["client_ip"] = str(fallback_ip).strip() if not is_ignored_loopback_ip(fallback_ip) else ""
                d_copy["is_online"] = is_online
                d_copy["last_seen_sec_ago"] = sec_ago
                d_copy["status_label"] = status_lbl
                img_t, wim_v, _ = extract_image_profile(d)
                d_copy["image_type"] = img_t
                d_copy["wim_version"] = wim_v
                if status_lbl in ("Zavrseno", "NEEDS_ATTENTION", "Servisiran (AGY)", "Kvar (AGY)"):
                    d_copy["handover_status"] = compute_handover_status(d)
                else:
                    d_copy["handover_status"] = "IN_PROGRESS"
                d_copy["has_screen_stream"] = (k in active_streams) or (d.get("device_id") in active_streams)

                # Propagacija i osiguranje senzorskih polja za svaki uređaj koji ih ima
                sensor_fields = ("cpu_percent", "cpu_temp", "ram_used", "ram_total", "ram_percent", "smart")
                for field in sensor_fields:
                    val = d.get(field)
                    if val in (None, ""):
                        tab_data = d.get("tab_data")
                        if isinstance(tab_data, dict) and tab_data.get(field) not in (None, ""):
                            val = tab_data.get(field)
                        elif isinstance(d.get("latest_report"), dict) and d.get("latest_report").get(field) not in (None, ""):
                            val = d.get("latest_report").get(field)
                        elif isinstance(d.get("sensors"), dict) and d.get("sensors").get(field) not in (None, ""):
                            val = d.get("sensors").get(field)

                    if val not in (None, ""):
                        if field == "smart":
                            if isinstance(val, dict):
                                d_copy["smart"] = val
                        else:
                            d_copy[field] = val
                    elif field in d_copy:
                        del d_copy[field]

                out[k] = d_copy
        return out

    def get_sessions_summary(self) -> dict:
        """Vraća listu aktivnih sesija sa proračunatom starošću."""
        now = time.time()
        sessions_list = []
        sessions_dict = {}
        with self.session_lock:
            for sid, s in self.fleet_sessions.items():
                sec_ago = int(now - s.get("last_seen", now))
                is_stale = (sec_ago > 30)
                s_copy = dict(s)
                s_copy["last_seen_sec_ago"] = sec_ago
                s_copy["is_stale"] = is_stale
                if is_stale:
                    s_copy["status"] = "STALE"
                    s_copy["status_label"] = "STALE"
                sessions_dict[sid] = s_copy
                sessions_list.append(s_copy)
        return {"sessions": sessions_list, "items": sessions_dict, "total": len(sessions_list)}

    def get_device_logs(self, dev_id: str, limit: int = 300) -> list:
        """Dohvata logove za dati uređaj iz memorije ili sa diska."""
        with self.fleet_lock:
            logs = self.fleet_logs.get(dev_id, [])
            rec = self.fleet_devices.get(dev_id)
            logs_cleared_for_new_session = isinstance(rec, dict) and bool(rec.get("_session_logs_cleared"))
            if not logs and not logs_cleared_for_new_session and self.live_logs_dir and os.path.isdir(self.live_logs_dir):
                for fn in os.listdir(self.live_logs_dir):
                    if fn.startswith(f"servis_deploy_{sanitize_id(dev_id)}_") and fn.endswith(".log"):
                        try:
                            with open(os.path.join(self.live_logs_dir, fn), "r", encoding="utf-8", errors="ignore") as f:
                                logs = [l.rstrip("\r\n") for l in f]
                                self.fleet_logs[dev_id] = list(logs)
                            break
                        except Exception:
                            pass
            return list(logs[-limit:]) if logs else []

    def _get_associated_device_keys(self, device_id: str) -> list[str]:
        """
        Vraća listu svih povezanih ključeva/identifikatora za dati uređaj
        (npr. sanitizovan ID, originalni ID, alias iz fleet_devices).
        """
        if not device_id:
            return []
        keys = [device_id, sanitize_id(device_id)]
        with self.fleet_lock:
            for k in list(keys):
                if k in self.fleet_devices:
                    d = self.fleet_devices[k]
                    if d.get("device_id"):
                        keys.append(d["device_id"])
                        keys.append(sanitize_id(d["device_id"]))
                    if d.get("computer_name"):
                        keys.append(d["computer_name"])
                        keys.append(sanitize_id(d["computer_name"]))
            for k, d in self.fleet_devices.items():
                if (
                    d.get("device_id") == device_id
                    or d.get("computer_name") == device_id
                    or sanitize_id(d.get("device_id", "")) == sanitize_id(device_id)
                ):
                    keys.append(k)
                    if d.get("device_id"):
                        keys.append(d["device_id"])
                    if d.get("computer_name"):
                        keys.append(d["computer_name"])
            upper_san = sanitize_id(device_id).upper()
            if upper_san in self._alias_index:
                keys.append(self._alias_index[upper_san])
            raw_up = str(device_id).strip().upper()
            if raw_up in self._serial_index:
                keys.append(self._serial_index[raw_up])
        seen = set()
        res = []
        for k in keys:
            if k and k not in seen:
                seen.add(k)
                res.append(k)
        return res

    def enqueue_command(self, device_id: str, action: str, params: dict = None) -> dict:
        """
        Kreira standardizovanu daljinsku komandu sa command_id (cmd_<uuid>), allowlist akcijom,
        params (default {}) i created_at (ISO UTC). Strogo odbija akcije van allowliste (IMP-102).
        Dodaje je u red za dati device_id (FIFO, maks. 20 komandi po uređaju radi zaštite memorije).
        """
        if not device_id or not isinstance(device_id, str) or not device_id.strip():
            raise ValueError("device_id ne sme biti prazan")

        clean_action, clean_params = validate_remote_command(action, params=params)
        cmd_id = f"cmd_{uuid.uuid4()}"
        cmd_dict = {
            "command_id": cmd_id,
            "device_id": str(device_id).strip(),
            "action": clean_action,
            "params": clean_params,
            "created_at": _utc_iso_now(),
        }

        # Primarni ključ za smeštanje u red
        associated = self._get_associated_device_keys(device_id)
        dev_key = associated[0] if associated else sanitize_id(device_id)

        with self.command_lock:
            if dev_key not in self.fleet_commands:
                self.fleet_commands[dev_key] = []
            queue = self.fleet_commands[dev_key]
            queue.append(cmd_dict)
            if len(queue) > 20:
                self.fleet_commands[dev_key] = queue[-20:]

        return dict(cmd_dict)

    @staticmethod
    def _extract_device_version_tuple(dev: dict):
        if not isinstance(dev, dict):
            return None
        candidates = [
            dev.get("wis_version"),
            dev.get("app_version"),
            dev.get("client_version"),
            dev.get("version"),
        ]
        rep = dev.get("latest_report")
        if isinstance(rep, dict):
            candidates.extend([
                rep.get("wis_version"),
                rep.get("app_version"),
                rep.get("client_version"),
                rep.get("version"),
            ])
        for cand in candidates:
            vt = _parse_semver_tuple(cand)
            if vt is not None:
                return vt
        return None

    def enqueue_fleet_command(
        self,
        action: str,
        params: dict = None,
        filter_status=None,
        filter_phase=None,
        version_lt: str = None,
        device_ids: list = None,
    ) -> dict:
        """
        IMP-102: Broadcast komande na sve uređaje flote koji zadovoljavaju opcione filtere
        (device_ids, filter_status, filter_phase, version_lt). Validira akciju strogo protiv allowliste.
        """
        clean_action, clean_params = validate_remote_command(action, params=params)

        # Validacija device_ids (opciona lista ID-jeva uređaja za bulk akcije)
        target_id_set = None
        if device_ids is not None:
            if not isinstance(device_ids, list):
                raise ValueError("Parametar 'device_ids' mora biti lista stringova.")
            if len(device_ids) > 0:
                target_id_set = set()
                for raw_id in device_ids:
                    if not isinstance(raw_id, str) or not raw_id.strip():
                        raise ValueError("Svaki element u 'device_ids' mora biti neprazan string.")
                    clean_id = raw_id.strip()
                    target_id_set.add(clean_id.lower())
                    target_id_set.add(sanitize_id(clean_id).lower())

        # Validacija filter_status
        status_tokens = None
        if filter_status is not None and filter_status != "":
            if isinstance(filter_status, str):
                status_tokens = [s.strip().lower() for s in filter_status.split(",") if s.strip()]
            elif isinstance(filter_status, list):
                if not all(isinstance(s, str) and s.strip() for s in filter_status):
                    raise ValueError("Parametar 'filter_status' mora biti string ili lista nepraznih stringova.")
                status_tokens = [s.strip().lower() for s in filter_status]
            else:
                raise ValueError("Parametar 'filter_status' mora biti string ili lista stringova.")

        # Validacija filter_phase
        phase_set = None
        if filter_phase is not None and filter_phase != "":
            raw_phases = filter_phase if isinstance(filter_phase, list) else [filter_phase]
            phase_set = set()
            for rp in raw_phases:
                if isinstance(rp, bool):
                    raise ValueError("Parametar 'filter_phase' mora biti ceo broj između 1 i 6.")
                try:
                    p_int = int(rp) if isinstance(rp, int) or (isinstance(rp, str) and rp.strip().isdigit()) else -1
                except (ValueError, TypeError):
                    p_int = -1
                if p_int < 1 or p_int > 6:
                    raise ValueError("Parametar 'filter_phase' mora biti ceo broj između 1 i 6.")
                phase_set.add(p_int)

        # Validacija version_lt
        target_ver = None
        if version_lt is not None and str(version_lt).strip() != "":
            if not isinstance(version_lt, str):
                raise ValueError("Parametar 'version_lt' mora biti semver string (npr. '3.5.5').")
            target_ver = _parse_semver_tuple(version_lt)
            if target_ver is None:
                raise ValueError(f"Nevalidan semver format za 'version_lt': '{version_lt}'.")

        devices_snapshot = self.get_devices_summary()
        matched_devices = []
        command_ids = []
        enqueued_cmds = []

        for dev_key, dev in devices_snapshot.items():
            if not isinstance(dev, dict):
                continue

            # 0. device_ids
            if target_id_set is not None:
                cand_values = (
                    dev_key,
                    dev.get("device_id"),
                    dev.get("computer_name"),
                    dev.get("serial_number"),
                    dev.get("serial"),
                )
                id_ok = False
                for cv in cand_values:
                    if not cv:
                        continue
                    cv_s = str(cv).strip()
                    if cv_s.lower() in target_id_set or sanitize_id(cv_s).lower() in target_id_set:
                        id_ok = True
                        break
                if not id_ok:
                    continue

            # 1. filter_status
            if status_tokens is not None:
                lbl_low = str(dev.get("status_label") or "").strip().lower()
                st_low = str(dev.get("status") or "").strip().lower()
                dep_low = str(dev.get("deployment_status") or "").strip().lower()
                ho_low = str(dev.get("handover_status") or "").strip().lower()
                is_on = bool(dev.get("is_online"))

                status_ok = False
                for tok in status_tokens:
                    if tok == "online":
                        if is_on:
                            status_ok = True
                            break
                    elif tok == "offline":
                        if (not is_on) or lbl_low == "offline":
                            status_ok = True
                            break
                    elif tok in ("active", "aktivno"):
                        if lbl_low in ("aktivno", "restart u toku", "upozorenje") or (
                            st_low == "active" and lbl_low not in ("zavrseno", "završeno", "offline")
                        ):
                            status_ok = True
                            break
                    elif tok in (lbl_low, st_low, dep_low, ho_low):
                        status_ok = True
                        break
                if not status_ok:
                    continue

            # 2. filter_phase
            if phase_set is not None:
                raw_p = dev.get("phase")
                try:
                    dev_p = int(raw_p) if raw_p is not None and not isinstance(raw_p, bool) else None
                except (ValueError, TypeError):
                    dev_p = None
                if dev_p not in phase_set:
                    continue

            # 3. version_lt
            if target_ver is not None:
                dev_ver = self._extract_device_version_tuple(dev)
                if dev_ver is None or not (dev_ver < target_ver):
                    continue

            cmd_dict = self.enqueue_command(dev_key, clean_action, params=clean_params)
            matched_devices.append(dev_key)
            command_ids.append(cmd_dict["command_id"])
            enqueued_cmds.append(cmd_dict)

        return {
            "status": "ok",
            "action": clean_action,
            "params": clean_params,
            "matched_devices": matched_devices,
            "count": len(matched_devices),
            "command_ids": command_ids,
            "commands": enqueued_cmds,
        }

    def record_command_ack(
        self,
        device_id: str,
        command_id: str,
        action: str = "",
        status: str = "ok",
        detail: str = "",
        applied_at=None,
    ) -> dict:
        """
        IMP-102: Beleži potvrdu izvršenja daljinske komande sa klijenta (POST /command-ack ili heartbeat executed_commands).
        Deduplikuje po command_id i uklanja eventualno zaostalu komandu istog ID-a iz pending reda.
        """
        if not device_id or not isinstance(device_id, str) or not device_id.strip():
            raise ValueError("device_id ne sme biti prazan")
        if not command_id or not isinstance(command_id, str) or not command_id.strip():
            raise ValueError("Polje 'command_id' je obavezno i mora biti neprazan string")

        clean_dev = device_id.strip()
        clean_cid = command_id.strip()[:128]
        clean_action = str(action or "").strip().lower()[:64]
        clean_status = str(status or "ok").strip()[:64] or "ok"
        clean_detail = str(detail or "").strip()[:1000]
        eff_applied = _format_iso_utc(applied_at)

        ack_rec = {
            "command_id": clean_cid,
            "device_id": clean_dev,
            "action": clean_action,
            "status": clean_status,
            "detail": clean_detail,
            "applied_at": eff_applied,
            "recorded_at": _utc_iso_now(),
        }

        keys = self._get_associated_device_keys(clean_dev)
        dev_key = keys[0] if keys else sanitize_id(clean_dev)

        with self.command_lock:
            hist = self.command_history.setdefault(dev_key, [])
            replaced = False
            for idx, existing in enumerate(hist):
                if existing.get("command_id") == clean_cid:
                    hist[idx] = ack_rec
                    replaced = True
                    break
            if not replaced:
                hist.append(ack_rec)
            if len(hist) > 100:
                self.command_history[dev_key] = hist[-100:]

            # Ako je command_id još u pending redu, ukloni ga da se ne bi ponovio
            for k in keys or [dev_key]:
                if k in self.fleet_commands:
                    self.fleet_commands[k] = [
                        c for c in self.fleet_commands[k]
                        if not (isinstance(c, dict) and c.get("command_id") == clean_cid)
                    ]
            hist_snapshot = [dict(x) for x in self.command_history[dev_key][-50:]]

        # Propagacija u fleet_devices ako zapis već postoji (van command_lock -> nema deadlock-a)
        with self.fleet_lock:
            target_k = None
            for k in keys or [dev_key]:
                if k in self.fleet_devices:
                    target_k = k
                    break
            if target_k is not None:
                rec = self.fleet_devices[target_k]
                rec["executed_commands"] = hist_snapshot
                rec["last_command_ack"] = dict(ack_rec)

        return dict(ack_rec)

    def get_command_history(self, device_id: str) -> list[dict]:
        """Vraća listu potvrđenih/izvršenih komandi za dati uređaj."""
        if not device_id:
            return []
        keys = self._get_associated_device_keys(device_id)
        with self.command_lock:
            items = []
            seen = set()
            for k in keys:
                for rec in self.command_history.get(k, []):
                    cid = rec.get("command_id")
                    if cid and cid in seen:
                        continue
                    if cid:
                        seen.add(cid)
                    items.append(dict(rec))
            return items

    def pop_pending_commands(self, device_id: str) -> list[dict]:
        """
        Vraća standardizovanu listu beklogovanih komandi za uređaj i prazni red za taj uređaj.
        Podržava i legacy zapise (string ili float created_at) preko normalize_command_record.
        """
        if not device_id:
            return []
        keys = self._get_associated_device_keys(device_id)
        with self.command_lock:
            cmds = []
            seen_ids = set()
            for k in keys:
                if k in self.fleet_commands:
                    for raw_c in self.fleet_commands[k]:
                        c = normalize_command_record(raw_c, device_id=device_id)
                        if not c:
                            continue
                        cid = c.get("command_id")
                        if cid and cid in seen_ids:
                            continue
                        if cid:
                            seen_ids.add(cid)
                        cmds.append(dict(c))
                    self.fleet_commands[k] = []
            return cmds

    def get_pending_commands(self, device_id: str) -> list[dict]:
        """
        Samo pregled standardizovanih komandi bez pražnjenja.
        """
        if not device_id:
            return []
        keys = self._get_associated_device_keys(device_id)
        with self.command_lock:
            cmds = []
            seen_ids = set()
            for k in keys:
                for raw_c in self.fleet_commands.get(k, []):
                    c = normalize_command_record(raw_c, device_id=device_id)
                    if not c:
                        continue
                    cid = c.get("command_id")
                    if cid and cid in seen_ids:
                        continue
                    if cid:
                        seen_ids.add(cid)
                    cmds.append(dict(c))
            return cmds

    def clear_commands(self, device_id: str) -> None:
        """
        Prazni komandni red za uređaj.
        """
        if not device_id:
            return
        keys = self._get_associated_device_keys(device_id)
        with self.command_lock:
            for k in keys:
                if k in self.fleet_commands:
                    self.fleet_commands[k] = []

    def record_autopilot_status(self, device_id: str, payload: dict, client_ip: str = "") -> dict:
        """
        IMP-114: Beleži kanonski Autopilot nalaz (uključujući WinPE pre-format forenziku po SN)
        uz strogu zaštitu integriteta (jednom potvrđen is_locked=True se nikada ne gazi).
        """
        if not device_id or not isinstance(device_id, str) or not device_id.strip():
            raise ValueError("device_id ne sme biti prazan")
        if not isinstance(payload, dict):
            raise ValueError("Telo zahteva mora biti JSON objekat")

        raw_dev_id = device_id.strip()
        ap_block = payload.get("autopilot") if isinstance(payload.get("autopilot"), dict) else payload

        incoming_hw = extract_hw_from_payload(payload)
        canonical_sn = self._extract_canonical_serial(payload, incoming_hw)
        if not canonical_sn and is_valid_canonical_serial(raw_dev_id):
            up_id = raw_dev_id.upper()
            if not up_id.startswith(("TK-", "DESKTOP-", "WIN-", "W-AAD-", "APCL-", "UNKNOWN")):
                canonical_sn = up_id

        comp_name = str(payload.get("computer_name") or raw_dev_id).strip()
        prev_host = str(payload.get("previous_hostname") or "").strip()
        default_src = str(ap_block.get("source") or payload.get("source") or "winpe_preformat").strip()
        normalized_in = normalize_autopilot_payload(ap_block, default_source=default_src)
        now = time.time()

        with self.fleet_lock:
            target_key = self._resolve_device_key_locked(
                comp_name,
                canonical_sn=canonical_sn,
                previous_hostname=prev_host,
            )
            if target_key not in self.fleet_devices:
                self.fleet_devices[target_key] = {
                    "computer_name": comp_name,
                    "device_id": payload.get("device_id") or target_key,
                    "status_label": "Aktivno",
                    "phase": 1,
                }
            rec = self.fleet_devices[target_key]
            merged_ap = merge_autopilot_status(rec.get("autopilot"), normalized_in, default_source=default_src)
            rec["autopilot"] = merged_ap
            rec["last_seen"] = now
            apply_device_ip_update(
                rec,
                incoming_ip=payload.get("ip"),
                incoming_network=payload.get("network") if isinstance(payload.get("network"), dict) else None,
                client_ip=client_ip,
            )
            if canonical_sn:
                self._serial_index[canonical_sn] = target_key
                if is_placeholder_hw_value(rec.get("serial_number")):
                    rec["serial_number"] = canonical_sn
            if incoming_hw:
                existing_hw = rec.get("hw") if isinstance(rec.get("hw"), dict) else {}
                rec["hw"] = merge_hw_dicts(existing_hw, incoming_hw)
                if canonical_sn and is_placeholder_hw_value(rec["hw"].get("serial")):
                    rec["hw"]["serial"] = canonical_sn
            elif canonical_sn:
                existing_hw = rec.get("hw") if isinstance(rec.get("hw"), dict) else {}
                if is_placeholder_hw_value(existing_hw.get("serial")):
                    existing_hw = dict(existing_hw)
                    existing_hw["serial"] = canonical_sn
                    rec["hw"] = existing_hw

            # Ako već postoji latest_report u memoriji, ažuriraj i njegov autopilot blok
            if isinstance(rec.get("latest_report"), dict):
                rec["latest_report"]["autopilot"] = merge_autopilot_status(
                    rec["latest_report"].get("autopilot"),
                    merged_ap,
                    default_source=default_src,
                )

            eff_sn = canonical_sn or self._extract_canonical_serial(rec, rec.get("hw"))
            return {
                "status": "ok",
                "device_id": target_key,
                "serial_number": eff_sn,
                "autopilot": dict(merged_ap),
            }

    def get_autopilot_status(self, device_id: str) -> tuple[str | None, dict | None]:
        """Dohvata sačuvani Autopilot status uređaja po ID-u, aliasu ili serijskom broju."""
        if not device_id or not isinstance(device_id, str) or not device_id.strip():
            return None, None
        raw_id = device_id.strip()
        san_id = sanitize_id(raw_id)
        with self.fleet_lock:
            target_key = None
            for cand in (
                raw_id,
                san_id,
                self._serial_index.get(raw_id.upper()),
                self._alias_index.get(san_id.upper()),
            ):
                if cand and cand in self.fleet_devices:
                    target_key = cand
                    break
            if target_key is None:
                return None, None
            ap = self.fleet_devices[target_key].get("autopilot")
            return target_key, (dict(ap) if isinstance(ap, dict) else {})


# Globalni singlton
FLEET_STORE = FleetStore()
