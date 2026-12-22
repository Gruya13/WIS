"""
servishub.drivers.pool
======================
Jedinstveni Content-Addressable (CAS) Driver Pool sa deduplikacijom na nivou .inf paketa,
Model Manifest datotekama i automatskim spajanjem sva 3 izvora drajvera:
1. Zvanični OEM Enterprise Driver Pack paketi (HP/Dell/Lenovo)
2. Microsoft Update Catalog .cab paketi
3. Berba drajvera sa klijenata (<Model>.tar / Windows DriverStore)
"""

from __future__ import annotations

import copy
import fnmatch
import functools
import gc
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from servishub.drivers.hwid import generate_hwid_candidates
from servishub.drivers.oem.catalogs import OemCatalogManager, TIER1_OEM_VENDORS, detect_oem_vendor
from servishub.drivers.oem.microsoft_surface import discover_surface_msi_entries, extract_msi_drivers
from servishub.drivers.version import is_catalog_driver_newer, parse_driver_date

try:
    from servishub.api.updates import (
        _FORBIDDEN_MODEL_PACK_EXTENSIONS,
        is_generic_model_pack_name,
        sanitize_model_pack_name,
    )
except Exception:
    _FORBIDDEN_MODEL_PACK_EXTENSIONS = (
        ".ps1", ".psm1", ".bat", ".cmd", ".vbs", ".vbe", ".js", ".jse",
        ".wsf", ".wsh", ".hta", ".scr", ".msi", ".msp", ".com", ".pif",
    )

    def sanitize_model_pack_name(model_name: Optional[str]) -> str:
        raw = str(model_name or "").strip()
        base = os.path.basename(raw.replace("\\", "/"))
        if base.lower().endswith(".tar"):
            base = base[:-4]
        clean = re.sub(r"[^a-zA-Z0-9._-]+", "_", base).strip("._")
        if not clean:
            raise ValueError("Nedostaje validno ime modela.")
        return clean[:80]

    def is_generic_model_pack_name(clean_model: Optional[str]) -> bool:
        val = str(clean_model or "").strip().lower()
        return val in (
            "", "unknown", "standardni_pc", "pc", "system_product_name",
            "to_be_filled_by_o.e.m", "to_be_filled_by_o_e_m", "default_string",
            "none", "oem",
        )


FORBIDDEN_DRIVER_EXTENSIONS = tuple(_FORBIDDEN_MODEL_PACK_EXTENSIONS)
_IGNORED_INBOX_INFS = frozenset({"prnms009.inf", "autorun.inf"})

# IMP-113 / IMP-134 (Opcija A): Stroga crna lista za 0% Firmware u Driver Pool-u iz SVIH izvora
# (harvest, oem_pack i ms_catalog): Class=Firmware, Firmware ClassGuid, UEFI\RES_* HWID-ovi
# i poznati CFU/FwUpdate INF/Catalog obrasci.
# VAŽNO: RAM-loaded mikro-firmware u Net/Bluetooth/MEDIA/System klasama (Intel Wi-Fi/BT, SST) NIJE blokiran.
BLOCKED_FIRMWARE_CLASSES = frozenset({"firmware"})
BLOCKED_HARVEST_FIRMWARE_CLASSES = BLOCKED_FIRMWARE_CLASSES
BLOCKED_FIRMWARE_CLASS_GUIDS = frozenset({
    "f2e7dd72-6468-4e36-b6f1-6488f42c1b52",
})
BLOCKED_HARVEST_FIRMWARE_CLASS_GUIDS = BLOCKED_FIRMWARE_CLASS_GUIDS
BLOCKED_FIRMWARE_INF_PATTERNS: Tuple[str, ...] = (
    "surfaceuefi*.inf",
    "surfacesam*.inf",
    "surfaceme*.inf",
    "surfacetouchpadprocessorupdate*.inf",
    "surfacecfuoverhid*.inf",
    "surfacestoragefwupdate*.inf",
    "prspbdrv*.inf",
    "*fwupdate*.inf",
)
BLOCKED_HARVEST_FIRMWARE_INF_PATTERNS = BLOCKED_FIRMWARE_INF_PATTERNS
BLOCKED_FIRMWARE_CATALOG_PATTERNS: Tuple[str, ...] = (
    "surfaceuefi*",
    "surfacesam*",
    "surfaceme*",
    "surfacetouchpadprocessorupdate*",
    "surfacecfuoverhid*",
    "surfacestoragefwupdate*",
    "prspbdrv*",
    "*fwupdate*",
)
BLOCKED_HARVEST_FIRMWARE_CATALOG_PATTERNS = BLOCKED_FIRMWARE_CATALOG_PATTERNS

_DCH_EXTENSION_CLASS_GUID = "e2f84ce7-8efa-411c-aa69-97454ca4cb57"
_DCH_SOFTWARE_COMPONENT_CLASS_GUID = "5c4c3332-344d-483c-8739-259e934c9cc8"

MAX_ARCHIVE_FILE_BYTES = int(os.environ.get("SERVIS_POOL_MAX_ARCHIVE_BYTES", str(16 * 1024 ** 3)))
MAX_ARCHIVE_UNPACKED_BYTES = int(os.environ.get("SERVIS_POOL_MAX_UNPACKED_BYTES", str(24 * 1024 ** 3)))
MAX_ARCHIVE_MEMBERS = int(os.environ.get("SERVIS_POOL_MAX_ARCHIVE_MEMBERS", "50000"))

_SOURCE_PRIORITY = {
    "oem_pack": 3,
    "ms_catalog": 2,
    "harvest": 1,
}

# Strogi 4-delni SUBSYS match (VEN + DEV + 8-hex SUBSYS) za IMP-89 / IMP-136
_STRICT_SUBSYS_RE = re.compile(r"VEN_[0-9A-F]{4}&DEV_[0-9A-F]{4}&SUBSYS_[0-9A-F]{8}", re.IGNORECASE)
_OS_BUILD_NUM_RE = re.compile(r"(?<!\d)(1904\d|22\d{3}|26\d{3}|27\d{3}|28\d{3})(?!\d)")
_COMPONENT_IDS_LINE_RE = re.compile(r"(?im)^\s*ComponentIDs\s*=\s*(.+)$")

# IMP-134: UEFI\RES_* firmware HWID obrazac (Windows ESRT / Capsule Firmware)
_BLOCKED_FIRMWARE_HWID_RE = re.compile(r"(?i)(?:^|[^A-Za-z0-9_])(UEFI\\RES_[A-Z0-9_{}-]{2,96})")

# IMP-135: Stroga lista pravih PnP/ACPI prefiksa za *XXXX HWID-ove (isključuje NDI ključeve tipa *physical, *tcpcheck)
_STAR_PNP_PREFIXES = (
    "PNP|INTC|INT|ACPI|IBM|LEN|HPQ|HPN|DLL|DEL|SYNA|SYN|ETD|ELAN|ELN|"
    "SMO|NTC|IFX|MSHW|MSF|ALPS|ALP|AMDI|AMD|WCOM|WEC|ATK|ASUS|FUJ|BOSC|"
    "QCOM|NVDA|RTK|CSC|ESSX|ESS|CIRR|MAX|TEXA|GDIX|GDX|FTSC|GXTP"
)
_STRICT_STAR_PNP_RE = re.compile(
    rf"^\*(?:(?:{_STAR_PNP_PREFIXES})[0-9A-F]{{4}}|ACPI(?=[0-9A-Z]*\d)[0-9A-Z]{{4}})$",
    re.IGNORECASE,
)

# Prepoznavanje HWID stringova unutar .inf datoteka (PCI, USB, Audio, ACPI, strogi *PnP, HID, NVMe, SCSI, SD, I2C/SPI, SWC, UEFI\RES_)
_POOL_INF_HWID_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_])("
    r"(?:PCI\\VEN_[0-9A-F]{4}&DEV_[0-9A-F]{4}(?:&SUBSYS_[0-9A-F]{8})?(?:&REV_[0-9A-F]{2,4})?)"
    r"|(?:USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}(?:&REV_[0-9A-F]{2,4})?(?:&MI_[0-9A-F]{2})?)"
    r"|(?:(?:HDAUDIO|INTELAUDIO)\\FUNC_\d+&VEN_[0-9A-F]{4}&DEV_[0-9A-F]{4}(?:&SUBSYS_[0-9A-F]{8})?(?:&REV_[0-9A-F]{2,4})?)"
    r"|(?:ACPI\\VEN_[A-Z0-9_]{3,6}&DEV_[A-Z0-9_]{3,6})"
    r"|(?:ACPI\\[A-Z]{3,4}[0-9A-F]{4}(?![A-Za-z0-9_]))"
    rf"|(?:\*(?:(?:{_STAR_PNP_PREFIXES})[0-9A-F]{{4}}|ACPI(?=[0-9A-Z]*\d)[0-9A-Z]{{4}})(?![A-Za-z0-9_]))"
    r"|(?:HID\\(?:VID_[0-9A-F]{4}&PID_[0-9A-F]{4}|VEN_[A-Z0-9_]{3,6}&DEV_[A-Z0-9_]{3,6})(?:&REV_[0-9A-F]{2,4})?(?:&MI_[0-9A-F]{2})?(?:&COL[0-9A-F]{2})?)"
    r"|(?:(?:BTHENUM|DISPLAY|SCSI|NVME|SD|I2C|SPI)\\[A-Z0-9_&.-]{4,64})"
    r"|(?:SWC\\[A-Z0-9_&.{}-]{3,96})"
    r"|(?:UEFI\\RES_[A-Z0-9_{}-]{2,96})"
    r")"
)

_IGNORED_HWID_SECTIONS_EXACT = frozenset({
    "version", "strings", "manufacturer", "destinationdirs", "defaultdestdir",
    "sourcedisksnames", "sourcedisksfiles", "controlflags", "classinstall32",
    "addreg", "delreg", "copyfiles", "delfiles", "renfiles",
})
_IGNORED_HWID_SECTION_SUFFIXES = (
    ".addreg", ".delreg", ".reg", ".ndi", ".copyfiles", ".delfiles",
    ".services", ".eventlog", ".logconfig", ".coinstallers",
    ".interfaces", ".wmi", ".hw", ".security", ".components",
)


@functools.lru_cache(maxsize=131072)
def is_valid_pool_hwid(hwid: str) -> bool:
    """
    Proverava da li je HWID validan za Driver Pool indeks (IMP-135):
    - Odbija prazne, `ROOT\\*`, `SWD\\*` i `UEFI\\RES_*` (firmware) ID-ove.
    - Za `*...` ID-ove dozvoljava isključivo prave ACPI/PnP ID-ove (`_STRICT_STAR_PNP_RE`),
      čime se odbacuju lažni NDI registry ključevi (`*physical`, `*tcpcheck`, `*mediatyp`, itd.).
    """
    norm = re.sub(r"\\+", r"\\", str(hwid or "").strip()).upper()
    if not norm:
        return False
    if norm.startswith(("ROOT\\", "SWD\\", "UEFI\\RES_")):
        return False
    if norm.startswith("*"):
        return bool(_STRICT_STAR_PNP_RE.match(norm))
    if "\\" in norm:
        return True
    if re.match(r"^(?:VEN_[A-Z0-9_]{3,6}&DEV_[A-Z0-9_]{3,6}|VID_[0-9A-F]{4}&PID_[0-9A-F]{4})$", norm):
        return True
    return False


def is_blocked_firmware_inf(
    inf_name: str = "",
    driver_class: str = "",
    class_guid: str = "",
    catalog_files: Optional[Sequence[str]] = None,
    hwids: Optional[Sequence[str]] = None,
) -> bool:
    """
    Vraća True ako INF paket pripada `Class=Firmware`, Windows Firmware `ClassGuid`
    (`f2e7dd72-6468-4e36-b6f1-6488f42c1b52`), `UEFI\\RES_*` HWID-u, ili poznatom firmware/CFU
    INF/Catalog obrascu (`SurfaceUEFI*`, `SurfaceSAM*`, `SurfaceME*`,
    `SurfaceTouchPadProcessorUpdate*`, `SurfaceCFUOverHid*`, `SurfaceStorageFwUpdate*`,
    `PRSpbDrv*`, `*FwUpdate*`).
    NE blokira RAM-loaded mikro-firmware unutar `Net`, `Bluetooth`, `MEDIA`, `System` klasa.
    """
    cls_norm = str(driver_class or "").strip().lower()
    if cls_norm in BLOCKED_FIRMWARE_CLASSES:
        return True
    guid_norm = str(class_guid or "").strip().strip("{}").strip().lower()
    if guid_norm and guid_norm in BLOCKED_FIRMWARE_CLASS_GUIDS:
        return True
    base = os.path.basename(str(inf_name or "").strip()).lower()
    if base and any(fnmatch.fnmatchcase(base, pat) for pat in BLOCKED_FIRMWARE_INF_PATTERNS):
        return True
    if catalog_files:
        for cat_item in catalog_files:
            cat_base = os.path.basename(str(cat_item or "").strip()).lower()
            if cat_base and any(fnmatch.fnmatchcase(cat_base, pat) for pat in BLOCKED_FIRMWARE_CATALOG_PATTERNS):
                return True
    if hwids:
        for hw in hwids:
            hw_norm = re.sub(r"\\+", r"\\", str(hw or "").strip()).upper()
            if hw_norm.startswith("UEFI\\RES_"):
                return True
    return False


def _quick_inf_header_is_blocked_firmware(inf_fp: str) -> bool:
    """
    Brza provera [Version] zaglavlja i UEFI\\RES_* obrazaca u .inf fajlu (prvih 64 KiB):
    proverava Class=Firmware, Firmware ClassGuid, CatalogFile firmware/CFU obrasce i UEFI\\RES_*.
    """
    try:
        with open(inf_fp, "rb") as f:
            raw = f.read(65536)
    except OSError:
        return False
    if not raw:
        return False
    if raw.startswith(b"\xff\xfe"):
        text = raw.decode("utf-16-le", errors="ignore")
    elif raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16-be", errors="ignore")
    elif raw.startswith(b"\xef\xbb\xbf"):
        text = raw[3:].decode("utf-8", errors="ignore")
    elif b"\x00" in raw[:256]:
        text = raw.decode("utf-16-le", errors="ignore")
    else:
        text = raw.decode("utf-8", errors="ignore")

    if _BLOCKED_FIRMWARE_HWID_RE.search(text):
        return True

    in_version = False
    drv_cls = ""
    drv_guid = ""
    cats: List[str] = []
    for raw_line in text.splitlines():
        line = _strip_inf_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            sec = line[1:-1].strip().lower()
            if in_version and sec != "version":
                break
            in_version = (sec == "version")
            continue
        if in_version and "=" in line:
            k, v = line.split("=", 1)
            kl = k.strip().lower()
            vv = v.strip().strip('"')
            if kl == "class":
                drv_cls = vv
            elif kl == "classguid":
                drv_guid = vv
            elif kl == "catalogfile" or kl.startswith("catalogfile."):
                if vv:
                    cats.append(vv)
    return is_blocked_firmware_inf(
        os.path.basename(inf_fp),
        drv_cls,
        class_guid=drv_guid,
        catalog_files=cats,
    )


def is_blocked_firmware_package(
    pmeta: Optional[Dict[str, Any]],
    pkg_dir: Optional[str] = None,
    force_harvest: bool = False,
) -> bool:
    """
    Opcija A (IMP-134): Proverava da li je paket blokirani firmware/CFU paket iz BILO KOG izvora
    (`harvest`, `oem_pack` ili `ms_catalog`) po metapodacima (`inf_name`, `driver_class`,
    `class_guid`, `catalog_files`, `hwids`) ili stvarnim `.inf`/`.cat` datotekama u `pkg_dir`.
    """
    if not isinstance(pmeta, dict):
        return False

    if is_blocked_firmware_inf(
        str(pmeta.get("inf_name") or ""),
        str(pmeta.get("driver_class") or ""),
        class_guid=str(pmeta.get("class_guid") or ""),
        catalog_files=pmeta.get("catalog_files") or (),
        hwids=pmeta.get("hwids") or (),
    ):
        return True
    for cls_item in (pmeta.get("driver_classes") or []):
        if is_blocked_firmware_inf("", str(cls_item or "")):
            return True
    for guid_item in (pmeta.get("class_guids") or []):
        if is_blocked_firmware_inf("", "", class_guid=str(guid_item or "")):
            return True
    for inf_item in (pmeta.get("inf_names") or []):
        if is_blocked_firmware_inf(str(inf_item or ""), ""):
            return True

    if pkg_dir and not os.path.islink(pkg_dir) and os.path.isdir(pkg_dir):
        has_stored_guid = bool(pmeta.get("class_guid") or pmeta.get("class_guids"))
        has_stored_cats = "catalog_files" in pmeta
        has_stored_hwids = bool(pmeta.get("hwids"))
        try:
            for cur_d, _, files in os.walk(pkg_dir, followlinks=False):
                for fn in files:
                    fn_low = fn.lower()
                    if fn_low.endswith(".inf"):
                        if is_blocked_firmware_inf(fn, ""):
                            return True
                        if not (has_stored_guid and has_stored_cats and has_stored_hwids):
                            inf_fp = os.path.join(cur_d, fn)
                            if not os.path.islink(inf_fp) and _quick_inf_header_is_blocked_firmware(inf_fp):
                                return True
                    elif fn_low.endswith(".cat"):
                        if is_blocked_firmware_inf("", "", catalog_files=(fn,)):
                            return True
        except OSError:
            pass
    return False


# Backward-compatible alias (IMP-113 -> IMP-134 Opcija A: sada blokira SVE izvore!)
is_blocked_harvest_firmware_package = is_blocked_firmware_package


def _get_dch_role(driver_class: str = "", class_guid: str = "") -> str:
    cls_low = str(driver_class or "").strip().lower()
    if cls_low == "extension":
        return "extension"
    if cls_low == "softwarecomponent":
        return "software_component"
    guid_norm = str(class_guid or "").strip().strip("{}").strip().lower()
    if guid_norm == _DCH_EXTENSION_CLASS_GUID:
        return "extension"
    if guid_norm == _DCH_SOFTWARE_COMPONENT_CLASS_GUID:
        return "software_component"
    return "base"


def _get_pkg_dch_role(pmeta: Optional[Dict[str, Any]]) -> str:
    """
    Određuje kanonsku DCH ulogu paketa (`base`, `extension` ili `software_component`),
    uzimajući u obzir `driver_class`, `class_guid` i eksplicitni `dch_role` (za zaštitu legacy indeksa).
    """
    if not isinstance(pmeta, dict):
        return "base"
    cls_role = _get_dch_role(
        str(pmeta.get("driver_class") or ""),
        str(pmeta.get("class_guid") or ""),
    )
    if cls_role != "base":
        return cls_role
    raw_role = str(pmeta.get("dch_role") or "").strip().lower()
    if raw_role in ("extension", "software_component"):
        return raw_role
    return "base"


# IMP-136: Detekcija OEM brenda za modele i drajver pakete (zabrana cross-OEM zagađenja)
_LENOVO_MTM_10_RE = re.compile(
    r"(?<![A-Z0-9])(?:20|21|82|83|11|12|13)(?=[A-Z0-9]{8}(?![A-Z0-9]))[A-Z0-9]*[A-Z][A-Z0-9]*(?![A-Z0-9])"
)
_LENOVO_MTM_4_RE = re.compile(
    r"(?<![A-Z0-9])(?:20|21|82|83|11|12|13)(?:[A-Z][A-Z0-9]|[0-9][A-Z])(?![A-Z0-9])"
)
_WIN_FEATURE_TOKEN_RE = re.compile(r"^(?:20|21)H[12]$")


@functools.lru_cache(maxsize=8192)
def _detect_oem_brand(text: str, *, is_model: bool = False) -> str:
    """
    Prepoznaje OEM brend (`hp`, `lenovo`, `dell`, `asus`, `acer`, `microsoft`, `fujitsu`,
    `msi`, `dynabook`) iz naziva modela ili metapodataka paketa (`provider` + `inf_name` +
    `catalog_files`). Neutralni vendori (`Intel`, `Realtek` bez OEM oznake, `AMD`, `NVIDIA`,
    `Synaptics`, `ELAN`, `Broadcom`, `Qualcomm`) vraćaju `""`.
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    up = raw.upper()

    # 1. Eksplicitni nazivi OEM brendova i karakteristični INF/paket obrasci
    # Microsoft Surface (pre MSI i MTM da ne dođe do kolizije sa npr. SKU 2107)
    if re.search(r"(?<![A-Z0-9])SURFACE", up):
        return "microsoft"

    # Dell (uključujući Dell Pro, hdxacpdell*, rtdusbad_dell, wavesapo*, wwanconfig)
    if (
        "DELL" in up
        or "WAVESAPO" in up
        or "WWANCONFIG" in up
        or re.search(
            r"(?<![A-Z0-9])(LATITUDE|OPTIPLEX|PRECISION|VOSTRO|INSPIRON|XPS|ALIENWARE)(?![A-Z0-9])",
            up,
        )
    ):
        return "dell"

    # HP (uključujući HP Inc., Elite/ProBook/ZBook/ProDesk/EliteDesk/mt45, hdxacphp*, _hpext*, wwancomdriver)
    if (
        "HEWLETT" in up
        or "HP INC" in up
        or "HP_INC" in up
        or "HP DEVELOPMENT" in up
        or "HDXACPHP" in up
        or "HDX_HP" in up
        or "HPEXT" in up
        or "HPCUSTOMCAP" in up
        or "HPANALYTICS" in up
        or "HPSYSINFO" in up
        or "HPWIRELESS" in up
        or "HPCOLLAB" in up
        or "WWANCOMDRIVER" in up
        or re.search(r"(?<![A-Z0-9])HPQ[A-Z0-9_]*", up)
        or re.search(r"(?<![A-Z0-9])HP(?![A-Z0-9])", up)
        or re.search(r"[_-]HP(?=[_.-]|$)", up)
        or re.search(
            r"(?<![A-Z0-9])(ELITEBOOK|PROBOOK|ZBOOK|ELITEDESK|PRODESK|ELITEONE|PROONE|"
            r"DRAGONFLY|PAVILION|ENVY|OMEN|VICTUS|OMNIBOOK|MT4[0-9]|MT3[0-9]|MT2[0-9])(?![A-Z0-9])",
            up,
        )
        or re.search(r"(?<![A-Z0-9])ELITE(?:[\s_-]+(?:X\d|MINI|STUDIO|FOLIO|\d{3,4}))(?![A-Z0-9])", up)
    ):
        return "hp"

    # Lenovo (uključujući ThinkPad/ThinkCentre/IdeaPad/ThinkBook/Yoga/Legion, hdxacplnv, _lnv, ibmpmsvc)
    if (
        "LENOVO" in up
        or "HDXACPLNV" in up
        or "HDX_LNV" in up
        or "IBMPMSVC" in up
        or "LITSSVC" in up
        or re.search(r"[_-]LNV(?=[_.-]|$)", up)
        or re.search(r"(?<![A-Z0-9])LNV[A-Z0-9_-]*\.(?:INF|CAT)(?![A-Z0-9])", up)
        or re.search(
            r"(?<![A-Z0-9])(THINKPAD|THINKCENTRE|THINKSTATION|THINKBOOK|IDEAPAD|IDEACENTRE|YOGA|LEGION)(?![A-Z0-9])",
            up,
        )
    ):
        return "lenovo"

    # ASUS
    if (
        re.search(r"(?<![A-Z0-9])(ASUS|ASUSTEK)", up)
        or re.search(r"(?<![A-Z0-9])(ZENBOOK|VIVOBOOK|PROART|EXPERTBOOK|TUF|ROG)(?![A-Z0-9])", up)
    ):
        return "asus"

    # Acer
    if (
        re.search(r"(?<![A-Z0-9])ACER(?![A-Z0-9])", up)
        or re.search(r"(?<![A-Z0-9])(TRAVELMATE|ASPIRE|NITRO|SWIFT|EXTENSA|VERITON|PREDATOR)(?![A-Z0-9])", up)
    ):
        return "acer"

    # Fujitsu
    if (
        re.search(r"(?<![A-Z0-9])FUJITSU", up)
        or re.search(r"(?<![A-Z0-9])(LIFEBOOK|ESPRIMO|CELSIUS)(?![A-Z0-9])", up)
        or re.search(r"(?<![A-Z0-9])FTS[_-]", up)
    ):
        return "fujitsu"

    # Dynabook / Toshiba
    if (
        re.search(r"(?<![A-Z0-9])(DYNABOOK|TOSHIBA)", up)
        or re.search(r"(?<![A-Z0-9])(TECRA|PORTEGE|PORTÉGÉ)(?![A-Z0-9])", up)
    ):
        return "dynabook"

    # MSI (odvojeno od .msi ekstenzije i od Microsoft)
    if (
        "MICRO-STAR" in up
        or "MICRO STAR" in up
        or re.search(r"(?<![A-Z0-9.])MSI(?![A-Z0-9])", up)
        or (is_model and re.search(r"(?<![A-Z0-9])(PRESTIGE|MODERN|KATANA|STEALTH|CREATOR)(?![A-Z0-9])", up))
    ):
        return "msi"

    # 2. Lenovo MTM (20xx/21xx/82xx/83xx/11xx/12xx/13xx) — izbegava 4-cifrene godine (2025) i Windows verzije (20H2/21H2)
    if _LENOVO_MTM_10_RE.search(up):
        return "lenovo"
    for m_mtm4 in _LENOVO_MTM_4_RE.finditer(up):
        tok = m_mtm4.group(0)
        if not _WIN_FEATURE_TOKEN_RE.match(tok):
            return "lenovo"

    return ""


def _detect_model_oem_brand(model: str = "", manufacturer: str = "") -> str:
    """Određuje OEM brend računara na osnovu `manufacturer` i `model`."""
    m_brand = detect_oem_vendor(manufacturer, model)
    if m_brand:
        return m_brand
    combined = f"{manufacturer or ''} {model or ''}".strip()
    return _detect_oem_brand(combined, is_model=True)


def _detect_package_oem_brand(pmeta: Optional[Dict[str, Any]]) -> str:
    """
    Određuje OEM brend drajver paketa na osnovu `provider`, `inf_name`, `inf_names` i `catalog_files`.
    Neutralni vendori (Intel, Realtek bez OEM sufiksa, AMD, NVIDIA, Synaptics, ELAN, Broadcom, Qualcomm) -> "".
    """
    if not isinstance(pmeta, dict):
        return ""
    parts: List[str] = []
    prov = str(pmeta.get("provider") or "").strip()
    if prov:
        parts.append(prov)
    inf_n = str(pmeta.get("inf_name") or "").strip()
    if inf_n:
        parts.append(inf_n)
    for fn in (pmeta.get("inf_names") or []):
        s = str(fn or "").strip()
        if s and s != inf_n:
            parts.append(s)
    for cat in (pmeta.get("catalog_files") or []):
        s = str(cat or "").strip()
        if s:
            parts.append(s)
    if not parts:
        return ""
    return _detect_oem_brand(" ".join(parts), is_model=False)


def _is_pkg_compatible_with_oem_brand(
    pmeta: Optional[Dict[str, Any]],
    model_brand: str,
) -> bool:
    """
    IMP-136: Ako je poznat OEM brend modela, odbija paket koji eksplicitno pripada drugom OEM brendu.
    Neutralni vendori (`pkg_brand == ""`) i paketi istog OEM brenda su uvek dozvoljeni.
    """
    mb = str(model_brand or "").strip().lower()
    if not mb:
        return True
    pb = _detect_package_oem_brand(pmeta)
    if not pb:
        return True
    return pb == mb


def _normalize_component_id(raw_id: str) -> str:
    clean = str(raw_id or "").strip().strip('"').strip("'").upper()
    clean = re.sub(r"\\+", r"\\", clean)
    if not clean or clean.startswith(("ROOT\\", "SWD\\")):
        return ""
    if not clean.startswith("SWC\\"):
        clean = f"SWC\\{clean}"
    return clean


def _normalize_os_build(raw_build: Any) -> str:
    text = str(raw_build or "").strip().upper()
    if not text:
        return ""
    m = _OS_BUILD_NUM_RE.search(text)
    if m:
        return m.group(1)
    if "25H2" in text:
        return "26200"
    if "24H2" in text:
        return "26100"
    if "23H2" in text:
        return "22631"
    if "22H2" in text:
        return "19045" if ("WIN10" in text or "WINDOWS 10" in text) else "22621"
    return ""


def _detect_os_build_from_dir(extracted_dir: str) -> str:
    if not extracted_dir or os.path.islink(extracted_dir) or not os.path.isdir(extracted_dir):
        return ""
    real_root = os.path.realpath(extracted_dir)
    for meta_name in ("harvest_meta.json", "delta_meta.json", "os_build.txt"):
        fp = os.path.join(real_root, meta_name)
        if os.path.islink(fp) or not os.path.isfile(fp):
            continue
        try:
            if os.path.commonpath([real_root, os.path.realpath(fp)]) != real_root:
                continue
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read(65536).strip()
            if meta_name.endswith(".json"):
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    cand = _normalize_os_build(obj.get("os_build") or obj.get("build") or "")
                    if cand:
                        return cand
            else:
                cand = _normalize_os_build(raw)
                if cand:
                    return cand
        except Exception:
            continue
    return ""


def _get_pkg_os_builds(pmeta: Optional[Dict[str, Any]]) -> set:
    if not isinstance(pmeta, dict):
        return set()
    builds = set()
    for b in (pmeta.get("os_builds") or []):
        nb = _normalize_os_build(b)
        if nb:
            builds.add(nb)
    nb_single = _normalize_os_build(pmeta.get("os_build"))
    if nb_single:
        builds.add(nb_single)
    return builds


def _is_pkg_compatible_with_os_build(pmeta: Optional[Dict[str, Any]], req_build: str) -> bool:
    """
    Sprečava slepo mešanje `26200` i `26100` (ili drugih) harvest-only paketa (IMP-113).
    Zvanični `oem_pack` / `ms_catalog` i legacy harvest paketi bez build metapodataka ostaju kompatibilni.
    """
    norm_req = _normalize_os_build(req_build)
    if not norm_req or not isinstance(pmeta, dict):
        return True
    raw_sources = pmeta.get("sources")
    if raw_sources is None:
        raw_sources = [pmeta.get("source")] if pmeta.get("source") else []
    sources = {str(s).strip().lower() for s in raw_sources if str(s).strip()}
    if "oem_pack" in sources or "ms_catalog" in sources:
        return True
    pkg_builds = _get_pkg_os_builds(pmeta)
    if not pkg_builds:
        return True
    return norm_req in pkg_builds


def _decode_inf_text(raw: bytes) -> str:
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16", errors="ignore")
        except Exception:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig", errors="ignore")
        except Exception:
            pass
    if raw[:400].count(b"\x00") > 10:
        try:
            return raw.decode("utf-16-le", errors="ignore")
        except Exception:
            pass
    try:
        return raw.decode("utf-8", errors="ignore")
    except Exception:
        return raw.decode("latin-1", errors="ignore")


def _strip_inf_comment(line: str) -> str:
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ";" and not in_quotes:
            return line[:idx]
    return line


def _resolve_inf_tokens(value: str, strings_map: Dict[str, str]) -> str:
    if "%" not in value or not strings_map:
        return value
    return re.sub(
        r"%([^%\r\n]+)%",
        lambda m: strings_map.get(m.group(1).strip().lower(), m.group(0)),
        value,
    )


def parse_inf_metadata(inf_path: str) -> Optional[Dict[str, Any]]:
    """
    Parsira Windows .inf datoteku u strukturisane metapodatke:
    driver_ver, driver_date, driver_class, provider, catalog_files, hwids.
    Vraća None ako fajl pripada ignorisanim inbox fajlovima ili nije validan drajver INF.
    """
    inf_name = os.path.basename(inf_path)
    if inf_name.lower() in _IGNORED_INBOX_INFS:
        return None

    try:
        with open(inf_path, "rb") as f:
            raw = f.read(4 * 1024 * 1024)
    except OSError:
        return None

    text = _decode_inf_text(raw)
    if not text.strip():
        return None

    section = ""
    version_kv: Dict[str, str] = {}
    strings_kv: Dict[str, str] = {}
    manufacturer_lines: List[str] = []
    section_lines: List[Tuple[str, str]] = []

    for raw_line in text.splitlines():
        cleaned = _strip_inf_comment(raw_line).strip()
        if not cleaned:
            continue
        sec_m = re.match(r"^\[([^\]]+)\]$", cleaned)
        if sec_m:
            section = sec_m.group(1).strip().lower()
            continue
        if section == "version" and "=" in cleaned:
            k, v = cleaned.split("=", 1)
            version_kv[k.strip().lower()] = v.strip().strip('"')
        elif (section == "strings" or section.startswith("strings.")) and "=" in cleaned:
            k, v = cleaned.split("=", 1)
            strings_kv[k.strip().lower()] = v.strip().strip('"')
        elif section == "manufacturer":
            manufacturer_lines.append(cleaned)
        elif section not in ("version", "strings") and not section.startswith("strings."):
            section_lines.append((section, cleaned))

    signature = _resolve_inf_tokens(version_kv.get("signature", ""), strings_kv).lower()
    if signature and "windows" not in signature and "chicago" not in signature:
        return None

    driver_class = _resolve_inf_tokens(version_kv.get("class", ""), strings_kv).strip()
    raw_class_guid = _resolve_inf_tokens(version_kv.get("classguid", ""), strings_kv).strip()
    class_guid = raw_class_guid.strip("{}").strip().lower()
    provider = _resolve_inf_tokens(version_kv.get("provider", ""), strings_kv).strip()
    raw_driver_ver = _resolve_inf_tokens(version_kv.get("driverver", ""), strings_kv).strip()

    driver_date = ""
    driver_ver = ""
    if raw_driver_ver:
        parts = [p.strip() for p in raw_driver_ver.split(",") if p.strip()]
        if len(parts) >= 2:
            parsed_d = parse_driver_date(parts[0])
            driver_date = parsed_d.strftime("%Y-%m-%d") if parsed_d else parts[0]
            driver_ver = parts[1]
        elif len(parts) == 1:
            if parse_driver_date(parts[0]) is not None:
                parsed_d = parse_driver_date(parts[0])
                driver_date = parsed_d.strftime("%Y-%m-%d") if parsed_d else parts[0]
            else:
                driver_ver = parts[0]

    catalog_files: List[str] = []
    for k, v in version_kv.items():
        if k == "catalogfile" or k.startswith("catalogfile."):
            cat_name = _resolve_inf_tokens(v, strings_kv).strip()
            if cat_name and cat_name not in catalog_files:
                catalog_files.append(cat_name)

    dch_role = _get_dch_role(driver_class, class_guid=class_guid)

    # IMP-135: Identifikuj [Models] / device sekcije iz [Manufacturer] kako HWID parser
    # ne bi izvlačio lažne ključeve iz [AddReg]/[Strings]/[SourceDisksFiles] sekcija.
    model_section_bases = {"models"}
    model_sections_exact = {"models"}
    for m_line in manufacturer_lines:
        r_mline = _resolve_inf_tokens(m_line, strings_kv)
        if "=" not in r_mline:
            continue
        _, rhs = r_mline.split("=", 1)
        m_parts = [p.strip().lower() for p in rhs.split(",") if p.strip()]
        if not m_parts:
            continue
        base_sec = m_parts[0]
        model_section_bases.add(base_sec)
        model_sections_exact.add(base_sec)
        for dec in m_parts[1:]:
            model_sections_exact.add(f"{base_sec}.{dec}")

    def _is_ignored_hwid_section(sec_name: str) -> bool:
        if not sec_name:
            return False
        if sec_name in _IGNORED_HWID_SECTIONS_EXACT or sec_name.startswith("strings."):
            return True
        return sec_name.endswith(_IGNORED_HWID_SECTION_SUFFIXES)

    def _is_model_section(sec_name: str) -> bool:
        if not sec_name or _is_ignored_hwid_section(sec_name):
            return False
        if sec_name in model_sections_exact:
            return True
        for bsec in model_section_bases:
            if sec_name == bsec or sec_name.startswith(f"{bsec}."):
                return True
        return False

    component_ids: List[str] = []
    seen_cids = set()
    model_scan_lines: List[str] = []
    fallback_scan_lines: List[str] = []
    all_body_lines: List[str] = []

    for sec_name, raw_cleaned in section_lines:
        rline = _resolve_inf_tokens(raw_cleaned, strings_kv)
        all_body_lines.append(rline)
        cid_m = _COMPONENT_IDS_LINE_RE.match(rline)
        if cid_m:
            for part in cid_m.group(1).split(","):
                cid = _normalize_component_id(part)
                if cid and cid not in seen_cids:
                    seen_cids.add(cid)
                    component_ids.append(cid)
            continue
        if _is_model_section(sec_name):
            # U Models sekcijama HWID je na desnoj strani '=' (InstallSec, HWID[, ...])
            model_scan_lines.append(rline.split("=", 1)[1] if "=" in rline else rline)
        elif not _is_ignored_hwid_section(sec_name):
            fallback_scan_lines.append(rline)

    # Uvek pokupi eventualne UEFI\RES_* firmware HWID-ove i SWC\ component ID-ove iz celog tela
    full_body_text = "\n".join(all_body_lines)
    uefi_fw_hwids: List[str] = []
    for u_match in _BLOCKED_FIRMWARE_HWID_RE.findall(full_body_text):
        u_norm = re.sub(r"\\+", r"\\", str(u_match).strip().upper())
        if u_norm and u_norm not in uefi_fw_hwids:
            uefi_fw_hwids.append(u_norm)

    primary_lines = model_scan_lines if model_scan_lines else fallback_scan_lines
    hwids: List[str] = []
    seen_hw = set()

    def _extract_hwids_from_lines(lines_to_scan: Sequence[str]) -> None:
        if not lines_to_scan:
            return
        body_str = "\n".join(lines_to_scan)
        for match in _POOL_INF_HWID_RE.findall(body_str):
            norm = re.sub(r"\\+", r"\\", str(match).strip().upper())
            if not norm or norm.startswith(("ROOT\\", "SWD\\")):
                continue
            if norm.startswith("UEFI\\RES_"):
                if norm not in seen_hw:
                    seen_hw.add(norm)
                    hwids.append(norm)
                continue
            if norm.startswith("SWC\\"):
                if norm not in seen_cids:
                    seen_cids.add(norm)
                    component_ids.append(norm)
                if dch_role != "software_component":
                    continue
            if not is_valid_pool_hwid(norm):
                continue
            if norm not in seen_hw:
                seen_hw.add(norm)
                hwids.append(norm)

    _extract_hwids_from_lines(primary_lines)
    # Ako Models sekcija postoji ali nije dala nijedan HWID (npr. neuobičajena struktura), probaj bezbedni fallback
    if not hwids and model_scan_lines and fallback_scan_lines:
        _extract_hwids_from_lines(fallback_scan_lines)

    # Dodaj eventualne UEFI\RES_* detektovane u drugim sekcijama da bi IMP-134 uvek blokirao firmware INF
    for u_hw in uefi_fw_hwids:
        if u_hw not in seen_hw:
            seen_hw.add(u_hw)
            hwids.append(u_hw)

    # Pokupi SWC\ reference iz ostalih non-AddReg/non-Strings sekcija za component_ids
    if model_scan_lines and fallback_scan_lines:
        for swc_m in re.findall(r"(?i)(?:^|[^A-Za-z0-9_])(SWC\\[A-Z0-9_&.{}-]{3,96})", "\n".join(fallback_scan_lines)):
            swc_norm = re.sub(r"\\+", r"\\", str(swc_m).strip().upper())
            if swc_norm and swc_norm not in seen_cids:
                seen_cids.add(swc_norm)
                component_ids.append(swc_norm)

    if not hwids and not component_ids and not driver_ver and not driver_class:
        return None

    return {
        "inf_name": inf_name,
        "inf_stem": os.path.splitext(inf_name)[0],
        "driver_class": driver_class,
        "class_guid": class_guid,
        "dch_role": dch_role,
        "provider": provider,
        "driver_date": driver_date,
        "driver_ver": driver_ver,
        "catalog_files": catalog_files,
        "hwids": hwids,
        "component_ids": component_ids,
    }


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_safe_archive_relpath(raw_name: str) -> bool:
    norm = (raw_name or "").replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or "\x00" in norm:
        return False
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    return ".." not in parts


def _assert_extracted_tree_safe(root_dir: str) -> None:
    real_root = os.path.realpath(root_dir)
    for dirpath, dirnames, filenames in os.walk(real_root, followlinks=False):
        for dn in dirnames:
            full_d = os.path.join(dirpath, dn)
            if os.path.islink(full_d):
                raise ValueError(f"Arhiva sadrži nedozvoljen symlink direktorijum: {dn}")
        for fn in filenames:
            full_f = os.path.join(dirpath, fn)
            if os.path.islink(full_f):
                raise ValueError(f"Arhiva sadrži nedozvoljen symlink fajl: {fn}")
            if os.path.commonpath([real_root, os.path.realpath(full_f)]) != real_root:
                raise ValueError(f"Detektovan path traversal posle ekstrakcije: {fn}")


def _extract_archive_safely(
    archive_path: str,
    dest_dir: str,
    max_archive_bytes: int = MAX_ARCHIVE_FILE_BYTES,
    max_unpacked_bytes: int = MAX_ARCHIVE_UNPACKED_BYTES,
    max_members: int = MAX_ARCHIVE_MEMBERS,
) -> None:
    """
    Bezbedno raspakuje .tar/.tar.gz/.tgz/.zip/.cab/.7z/.exe(SFX) arhive u `dest_dir`
    sa strogim path-traversal, symlink/hardlink i size-limit proverama.
    """
    if os.path.islink(archive_path):
        raise ValueError(f"Odbijeno raspakivanje simboličkog linka: {archive_path}")
    ap = os.path.abspath(archive_path)
    if max_archive_bytes > 0 and os.path.getsize(ap) > max_archive_bytes:
        raise ValueError(f"Arhiva '{os.path.basename(ap)}' premašuje maksimalnu dozvoljenu veličinu ({max_archive_bytes} B).")
    lower = ap.lower()
    os.makedirs(dest_dir, exist_ok=True)
    real_dest = os.path.realpath(dest_dir)

    # 1. TAR / TAR.GZ / TGZ
    if lower.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        total_unpacked = 0
        with tarfile.open(ap, "r:*") as tf:
            members = tf.getmembers()
            if max_members > 0 and len(members) > max_members:
                raise ValueError(f"Arhiva sadrži previše članova ({len(members)} > {max_members}).")
            for member in members:
                if not _is_safe_archive_relpath(member.name):
                    raise ValueError(f"Nedozvoljena putanja unutar .tar arhive: '{member.name}'.")
                if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                    raise ValueError(f"Nedozvoljen link/device član unutar .tar arhive: '{member.name}'.")
                if member.isreg():
                    if member.size < 0 or (max_unpacked_bytes > 0 and (total_unpacked + member.size) > max_unpacked_bytes):
                        raise ValueError(f"Arhiva premašuje maksimalnu raspakovanu veličinu ({max_unpacked_bytes} B).")
                    total_unpacked += int(member.size)
            actual_written = 0
            for member in members:
                if member.isdir():
                    target = os.path.realpath(os.path.join(real_dest, member.name))
                    if os.path.commonpath([real_dest, target]) != real_dest:
                        raise ValueError(f"Path traversal direktorijuma u .tar: '{member.name}'.")
                    os.makedirs(target, exist_ok=True)
                elif member.isreg():
                    rel = member.name.replace("\\", "/").lstrip("/")
                    target = os.path.realpath(os.path.join(real_dest, rel))
                    if os.path.commonpath([real_dest, target]) != real_dest:
                        raise ValueError(f"Path traversal fajla u .tar: '{member.name}'.")
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    src_f = tf.extractfile(member)
                    if src_f is not None:
                        with src_f, open(target, "wb") as out_f:
                            while True:
                                chunk = src_f.read(65536)
                                if not chunk:
                                    break
                                actual_written += len(chunk)
                                if max_unpacked_bytes > 0 and actual_written > max_unpacked_bytes:
                                    raise ValueError(f"Arhiva premašuje maksimalnu raspakovanu veličinu ({max_unpacked_bytes} B).")
                                out_f.write(chunk)
        _assert_extracted_tree_safe(real_dest)
        return

    # 2. ZIP
    if lower.endswith(".zip"):
        with zipfile.ZipFile(ap, "r") as zf:
            infos = zf.infolist()
            if max_members > 0 and len(infos) > max_members:
                raise ValueError(f".zip arhiva sadrži previše članova ({len(infos)} > {max_members}).")
            total_unpacked = 0
            for info in infos:
                if not _is_safe_archive_relpath(info.filename):
                    raise ValueError(f"Nedozvoljena putanja unutar .zip arhive: '{info.filename}'.")
                # Unix symlink bit u external_attr
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError(f"Nedozvoljen symlink unutar .zip arhive: '{info.filename}'.")
                if not info.is_dir():
                    total_unpacked += int(info.file_size or 0)
                    if max_unpacked_bytes > 0 and total_unpacked > max_unpacked_bytes:
                        raise ValueError(f".zip arhiva premašuje maksimalnu raspakovanu veličinu ({max_unpacked_bytes} B).")
            actual_written = 0
            for info in infos:
                if info.is_dir():
                    target = os.path.realpath(os.path.join(real_dest, info.filename))
                    if os.path.commonpath([real_dest, target]) == real_dest:
                        os.makedirs(target, exist_ok=True)
                    continue
                target = os.path.realpath(os.path.join(real_dest, info.filename))
                if os.path.commonpath([real_dest, target]) != real_dest:
                    raise ValueError(f"Path traversal u .zip: '{info.filename}'.")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info, "r") as src_f, open(target, "wb") as out_f:
                    while True:
                        chunk = src_f.read(65536)
                        if not chunk:
                            break
                        actual_written += len(chunk)
                        if max_unpacked_bytes > 0 and actual_written > max_unpacked_bytes:
                            raise ValueError(f".zip arhiva premašuje maksimalnu raspakovanu veličinu ({max_unpacked_bytes} B).")
                        out_f.write(chunk)
        _assert_extracted_tree_safe(real_dest)
        return

    # 3. CAB (bsdtar / cabextract)
    if lower.endswith(".cab"):
        bsdtar_bin = shutil.which("bsdtar")
        cabextract_bin = shutil.which("cabextract")
        if bsdtar_bin:
            p = subprocess.run([bsdtar_bin, "-xf", ap, "-C", dest_dir], capture_output=True, text=True, timeout=300, check=False)
            if p.returncode == 0:
                _assert_extracted_tree_safe(dest_dir)
                return
        if cabextract_bin:
            p = subprocess.run([cabextract_bin, "-q", "-d", dest_dir, ap], capture_output=True, text=True, timeout=300, check=False)
            if p.returncode == 0:
                _assert_extracted_tree_safe(dest_dir)
                return
        raise RuntimeError(f"Raspakivanje .cab arhive '{os.path.basename(ap)}' nije uspelo (proverite bsdtar/cabextract).")

    # 3b. MSI (Microsoft Surface Drivers & Firmware preko msiextract)
    if lower.endswith(".msi"):
        extract_msi_drivers(ap, real_dest)
        _assert_extracted_tree_safe(real_dest)
        return

    # 4. 7Z / SFX EXE (HP SoftPaq, Lenovo SCCM)
    extract_cmds: List[List[str]] = []
    for seven_bin in ("7z", "7zz", "7za"):
        found = shutil.which(seven_bin)
        if found:
            extract_cmds.append([found, "x", "-y", f"-o{dest_dir}", ap])
            break
    bsdtar_bin = shutil.which("bsdtar")
    if bsdtar_bin:
        extract_cmds.append([bsdtar_bin, "-xf", ap, "-C", dest_dir])
    inno_bin = shutil.which("innoextract")
    if inno_bin:
        extract_cmds.append([inno_bin, "-s", "-d", dest_dir, ap])

    last_err = ""
    for cmd in extract_cmds:
        # Očisti parcijalne fajlove iz neuspelog pokušaja
        for entry in os.listdir(dest_dir):
            ep = os.path.join(dest_dir, entry)
            if os.path.isdir(ep):
                shutil.rmtree(ep, ignore_errors=True)
            else:
                os.remove(ep)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        has_files = any(os.scandir(dest_dir))
        if proc.returncode == 0 or (has_files and any(
            fn.lower().endswith(".inf")
            for _, _, files in os.walk(dest_dir)
            for fn in files
        )):
            _assert_extracted_tree_safe(dest_dir)
            return
        last_err = (proc.stderr or proc.stdout or "").strip()[:300]

    raise RuntimeError(f"Neuspešno raspakivanje arhive '{os.path.basename(ap)}': {last_err or 'nedostaje 7z/bsdtar/innoextract'}")


class _HashingFileWrapper:
    """Omotač oko binarnog fajla koji u jednom prolazu računa SHA-256 tokom pisanja na disk."""

    def __init__(self, raw_file):
        self._f = raw_file
        self._hasher = hashlib.sha256()

    def write(self, data):
        if data:
            self._hasher.update(data)
        return self._f.write(data)

    def flush(self):
        return self._f.flush()

    def tell(self):
        return self._f.tell()

    def seekable(self):
        return False

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


class DriverPoolManager:
    """
    Centralni Content-Addressable Driver Pool sa deduplikacijom na nivou .inf paketa,
    Model Manifestima i integrisanim OEM Enterprise katalozima.
    """

    def __init__(
        self,
        pool_dir: str,
        catalog_mgr: Optional[OemCatalogManager] = None,
        max_bundles_gb: Optional[float] = None,
        bundle_ttl_hours: Optional[float] = None,
        delete_ingested_archives: Optional[bool] = None,
        oem_catalog_stale_hours: Optional[float] = None,
        bundle_cache_min_hits: Optional[int] = None,
        bundle_cache_max_gb: Optional[float] = None,
        bundles_dir: Optional[str] = None,
    ):
        self.pool_dir = os.path.abspath(pool_dir)
        self.packages_dir = os.path.join(self.pool_dir, "packages")
        self.manifests_dir = os.path.join(self.pool_dir, "manifests")
        env_bundles_dir = os.environ.get("SERVIS_POOL_BUNDLES_DIR", "").strip()
        if bundles_dir:
            self.bundles_dir = os.path.abspath(bundles_dir)
        elif env_bundles_dir:
            self.bundles_dir = os.path.abspath(env_bundles_dir)
        else:
            self.bundles_dir = os.path.join(self.pool_dir, "bundles")
        self.catalogs_dir = os.path.join(self.pool_dir, "oem_catalogs")
        self.index_path = os.path.join(self.pool_dir, "pool_index.json")

        try:
            from servishub.config import (
                DEFAULT_BUNDLE_CACHE_MAX_GB,
                DEFAULT_BUNDLE_CACHE_MIN_HITS,
                DEFAULT_BUNDLE_TTL_HOURS,
                DEFAULT_MAX_BUNDLES_GB,
                DEFAULT_OEM_CATALOG_STALE_HOURS,
            )
        except Exception:
            DEFAULT_MAX_BUNDLES_GB = 16.0
            DEFAULT_BUNDLE_TTL_HOURS = 24.0
            DEFAULT_OEM_CATALOG_STALE_HOURS = 72.0
            DEFAULT_BUNDLE_CACHE_MIN_HITS = 2
            DEFAULT_BUNDLE_CACHE_MAX_GB = 4.0

        self.max_bundles_gb = float(max_bundles_gb) if max_bundles_gb is not None else float(DEFAULT_MAX_BUNDLES_GB)
        self.bundle_ttl_hours = float(bundle_ttl_hours) if bundle_ttl_hours is not None else float(DEFAULT_BUNDLE_TTL_HOURS)
        self.bundle_cache_min_hits = max(
            1, int(bundle_cache_min_hits) if bundle_cache_min_hits is not None else int(DEFAULT_BUNDLE_CACHE_MIN_HITS)
        )
        max_single_gb = float(bundle_cache_max_gb) if bundle_cache_max_gb is not None else float(DEFAULT_BUNDLE_CACHE_MAX_GB)
        self.bundle_cache_max_bytes = int(max(0.0, max_single_gb) * (1024 ** 3))
        self.delete_ingested_archives = bool(delete_ingested_archives) if delete_ingested_archives is not None else False
        self.oem_catalog_stale_hours = (
            float(oem_catalog_stale_hours)
            if oem_catalog_stale_hours is not None
            else float(DEFAULT_OEM_CATALOG_STALE_HOURS)
        )

        self.lock = threading.RLock()
        self._stats_cache_lock = threading.Lock()
        self._stats_cache: Optional[Dict[str, Any]] = None
        self._stats_last_snapshot: Optional[Dict[str, Any]] = None
        self._stats_cache_ts: float = 0.0
        self._stats_cache_ttl: float = 15.0
        self._stats_version = 0
        self._index_cache: Optional[Dict[str, Any]] = None
        self._index_cache_sig: Optional[Tuple[int, int]] = None
        self.catalog_mgr = catalog_mgr or OemCatalogManager(catalogs_dir=self.catalogs_dir)
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self._active_dedup_jobs: Dict[str, Dict[str, Any]] = {}

        os.makedirs(self.packages_dir, exist_ok=True)
        os.makedirs(self.manifests_dir, exist_ok=True)
        os.makedirs(self.bundles_dir, exist_ok=True)
        os.makedirs(self.catalogs_dir, exist_ok=True)

        self.cleanup_stale_temp_dirs()
        self._ensure_index_loaded()

    @staticmethod
    def cleanup_stale_temp_dirs(temp_root: Optional[str] = None) -> int:
        """
        Briše zaostale `wis-pool-extract-*` privremene direktorijume iz temp foldera
        strogo bez praćenja simboličkih linkova.
        """
        root = temp_root or tempfile.gettempdir()
        if not root or not os.path.isdir(root):
            return 0
        cleaned = 0
        try:
            with os.scandir(root) as it:
                for entry in it:
                    if not entry.name.startswith("wis-pool-extract-"):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            shutil.rmtree(entry.path, ignore_errors=True)
                            cleaned += 1
                    except OSError:
                        continue
        except OSError:
            pass
        return cleaned

    def _invalidate_stats_cache(self) -> None:
        with self._stats_cache_lock:
            self._stats_version += 1
            self._stats_cache = None

    def invalidate_stats_cache(self) -> None:
        """Javna invalidacija keširane statistike Driver Pool-a."""
        self._invalidate_stats_cache()

    @staticmethod
    def _empty_index() -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "updated_at": datetime.now().isoformat(),
            "packages": {},
            "hwid_winners": {},
            "hwid_winners_by_build": {},
            "dch_extensions": {},
            "dch_components": {},
            "rejected_packages": [],
            "ingested_archives": {},
            "model_hits": {},
            "stats": {
                "dedup_hits": 0,
                "dedup_saved_bytes": 0,
                "older_skipped_count": 0,
                "ingests_count": 0,
            },
        }

    def _ensure_index_loaded(self) -> Dict[str, Any]:
        with self.lock:
            if os.path.isfile(self.index_path):
                try:
                    st = os.stat(self.index_path)
                    sig = (int(st.st_mtime_ns), int(st.st_size))
                    if self._index_cache is not None and self._index_cache_sig == sig:
                        return self._index_cache
                    with open(self.index_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and isinstance(data.get("packages"), dict):
                        data.setdefault("hwid_winners", {})
                        data.setdefault("hwid_winners_by_build", {})
                        data.setdefault("dch_extensions", {})
                        data.setdefault("dch_components", {})
                        data.setdefault("rejected_packages", [])
                        data.setdefault("ingested_archives", {})
                        data.setdefault("model_hits", {})
                        st_map = data.setdefault("stats", {})
                        st_map.setdefault("dedup_hits", 0)
                        st_map.setdefault("dedup_saved_bytes", 0)
                        st_map.setdefault("older_skipped_count", 0)
                        st_map.setdefault("ingests_count", 0)
                        self._index_cache = data
                        self._index_cache_sig = sig
                        return data
                except Exception:
                    self._index_cache = None
                    self._index_cache_sig = None
            fresh = self._empty_index()
            self._save_index_locked(fresh)
            return fresh

    def _save_index_locked(self, index_data: Dict[str, Any]) -> None:
        index_data["updated_at"] = datetime.now().isoformat()
        tmp_path = f"{self.index_path}.{uuid.uuid4().hex[:6]}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(index_data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, self.index_path)
        try:
            st = os.stat(self.index_path)
            self._index_cache = index_data
            self._index_cache_sig = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            self._index_cache = None
            self._index_cache_sig = None
        self._invalidate_stats_cache()

    @staticmethod
    def _manifest_key(model: str) -> str:
        clean = sanitize_model_pack_name(model)
        return clean

    def _manifest_path(self, clean_model: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", clean_model).strip("._") or "unknown"
        return os.path.join(self.manifests_dir, f"{safe}.json")

    def _load_manifest_locked(self, clean_model: str) -> Optional[Dict[str, Any]]:
        path = self._manifest_path(clean_model)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            return None
        return None

    def _save_manifest_locked(self, clean_model: str, manifest: Dict[str, Any]) -> None:
        path = self._manifest_path(clean_model)
        tmp_path = f"{path}.{uuid.uuid4().hex[:6]}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
        self._invalidate_stats_cache()

    @staticmethod
    def _is_package_better(cand: Dict[str, Any], existing: Dict[str, Any]) -> bool:
        """
        Određuje da li je `cand` paket strogo bolji od `existing` paketa za isti HWID:
        1. Potpisan paket (has_cat=True) uvek pobeđuje nepotpisani (has_cat=False).
        2. Potpisan (`has_cat=True`) `oem_pack` UVEK pobeđuje `ms_catalog` i `harvest` bez obzira na DriverDate;
           novija verzija/datum pobeđuje `oem_pack` samo ako je i kandidat takođe `oem_pack`.
        3. Strogo novija DriverDate/DriverVer verzija pobeđuje (is_catalog_driver_newer).
        4. Ako su verzije/datumi identični: viši prioritet izvora (oem_pack > ms_catalog > harvest) pobeđuje.
        """
        c_cat = bool(cand.get("has_cat"))
        e_cat = bool(existing.get("has_cat"))
        if c_cat != e_cat:
            return c_cat

        c_sources = set(cand.get("sources") or ([cand.get("source")] if cand.get("source") else []))
        e_sources = set(existing.get("sources") or ([existing.get("source")] if existing.get("source") else []))
        c_is_oem = "oem_pack" in c_sources
        e_is_oem = "oem_pack" in e_sources
        if c_cat and e_cat and (c_is_oem != e_is_oem):
            return c_is_oem

        c_ver = str(cand.get("driver_ver") or "")
        c_date = str(cand.get("driver_date") or "")
        e_ver = str(existing.get("driver_ver") or "")
        e_date = str(existing.get("driver_date") or "")

        if is_catalog_driver_newer(e_ver, e_date, c_ver, c_date):
            return True
        if is_catalog_driver_newer(c_ver, c_date, e_ver, e_date):
            return False

        # Identična verzija i datum: proveri prioritet izvora
        c_prio = max((_SOURCE_PRIORITY.get(s, 0) for s in c_sources), default=0)
        e_prio = max((_SOURCE_PRIORITY.get(s, 0) for s in e_sources), default=0)
        return c_prio > e_prio

    def _discover_package_units(self, extracted_dir: str) -> List[Dict[str, Any]]:
        """
        Pronalazi pojedinačne .inf drajver jedinice unutar raspakovanog stabla
        tako da relativne putanje unutar svakog paketa budu kanonske (nezavisne od wrapper foldera).
        """
        root_abs = os.path.abspath(extracted_dir)
        infs_by_dir: Dict[str, List[str]] = {}
        for dirpath, _, filenames in os.walk(root_abs, followlinks=False):
            inf_files = sorted(fn for fn in filenames if fn.lower().endswith(".inf"))
            if inf_files:
                infs_by_dir[dirpath] = inf_files

        units: List[Dict[str, Any]] = []
        inf_dirs_set = set(infs_by_dir.keys())

        for inf_dir in sorted(infs_by_dir.keys()):
            inf_names = infs_by_dir[inf_dir]
            parsed_infs: List[Tuple[str, Dict[str, Any]]] = []
            for fn in inf_names:
                meta = parse_inf_metadata(os.path.join(inf_dir, fn))
                if meta is not None:
                    parsed_infs.append((fn, meta))
            if not parsed_infs:
                continue

            # Pokupi sve fajlove u ovom inf_dir (uključujući podfoldere bez sopstvenog .inf-a)
            dir_all_files: List[Tuple[str, str]] = []
            for cur_dir, dirnames, filenames in os.walk(inf_dir, followlinks=False):
                # Ne ulazimo u poddirektorijume koji imaju sopstvene .inf fajlove
                dirnames[:] = [d for d in sorted(dirnames) if os.path.join(cur_dir, d) not in inf_dirs_set]
                for fn in sorted(filenames):
                    full_p = os.path.join(cur_dir, fn)
                    if os.path.islink(full_p):
                        continue
                    rel_p = os.path.relpath(full_p, inf_dir).replace("\\", "/")
                    dir_all_files.append((rel_p, full_p))

            # Odredi da li u folderu postoje zasebni mali .inf paketi bez deljenih binarca
            non_inf_cat_files = [
                rel for rel, _ in dir_all_files
                if not rel.lower().endswith((".inf", ".cat"))
                and not rel.lower().endswith(FORBIDDEN_DRIVER_EXTENSIONS)
            ]

            if len(parsed_infs) == 1 or len(non_inf_cat_files) > 0:
                # 1 paket za ceo list-folder (ignorišemo prnms009.inf i zabranjene skripte kasnije)
                primary_fn, primary_meta = parsed_infs[0]
                all_hwids: List[str] = []
                seen_h = set()
                all_cids: List[str] = []
                seen_c = set()
                all_inf_names: List[str] = []
                all_classes: List[str] = []
                all_class_guids: List[str] = []
                all_catalog_files: List[str] = []
                best_ver = primary_meta["driver_ver"]
                best_date = primary_meta["driver_date"]
                best_inf_name = primary_fn
                best_inf_stem = primary_meta["inf_stem"]

                for fn, pm in parsed_infs:
                    all_inf_names.append(fn)
                    if pm.get("driver_class") and pm["driver_class"] not in all_classes:
                        all_classes.append(pm["driver_class"])
                    if pm.get("class_guid") and pm["class_guid"] not in all_class_guids:
                        all_class_guids.append(pm["class_guid"])
                    for cat_f in (pm.get("catalog_files") or []):
                        if cat_f and cat_f not in all_catalog_files:
                            all_catalog_files.append(cat_f)
                    if is_catalog_driver_newer(best_ver, best_date, pm["driver_ver"], pm["driver_date"]):
                        best_ver = pm["driver_ver"]
                        best_date = pm["driver_date"]
                        best_inf_name = fn
                        best_inf_stem = pm["inf_stem"]
                    for h in pm["hwids"]:
                        if h not in seen_h:
                            seen_h.add(h)
                            all_hwids.append(h)
                    for cid in (pm.get("component_ids") or []):
                        if cid not in seen_c:
                            seen_c.add(cid)
                            all_cids.append(cid)

                excluded_lower = _IGNORED_INBOX_INFS
                unit_files = [
                    (rel, fp) for rel, fp in dir_all_files
                    if os.path.basename(rel).lower() not in excluded_lower
                ]
                roles = {pm.get("dch_role") or _get_dch_role(pm.get("driver_class", ""), pm.get("class_guid", "")) for _, pm in parsed_infs}
                unit_role = primary_meta.get("dch_role") or _get_dch_role(primary_meta.get("driver_class", ""), primary_meta.get("class_guid", ""))
                if "base" in roles:
                    unit_role = "base"
                units.append({
                    "inf_name": best_inf_name,
                    "inf_stem": best_inf_stem,
                    "inf_names": all_inf_names,
                    "driver_class": primary_meta["driver_class"],
                    "driver_classes": all_classes,
                    "class_guid": primary_meta.get("class_guid", ""),
                    "class_guids": all_class_guids,
                    "catalog_files": all_catalog_files,
                    "dch_role": unit_role,
                    "provider": primary_meta["provider"],
                    "driver_ver": best_ver,
                    "driver_date": best_date,
                    "hwids": all_hwids,
                    "component_ids": all_cids,
                    "files": unit_files,
                })
            else:
                # Više samostalnih .inf fajlova u istom folderu bez deljenih binarca
                cat_lookup = {os.path.basename(rel).lower(): (rel, fp) for rel, fp in dir_all_files if rel.lower().endswith(".cat")}
                forbidden_files = [(rel, fp) for rel, fp in dir_all_files if rel.lower().endswith(FORBIDDEN_DRIVER_EXTENSIONS)]
                for fn, pm in parsed_infs:
                    inf_rel = fn
                    inf_fp = os.path.join(inf_dir, fn)
                    u_files: List[Tuple[str, str]] = [(inf_rel, inf_fp)]
                    for cat_decl in pm.get("catalog_files") or []:
                        c_pair = cat_lookup.get(os.path.basename(cat_decl).lower())
                        if c_pair and c_pair not in u_files:
                            u_files.append(c_pair)
                    stem_cat = f"{pm['inf_stem'].lower()}.cat"
                    if stem_cat in cat_lookup and cat_lookup[stem_cat] not in u_files:
                        u_files.append(cat_lookup[stem_cat])
                    u_files.extend(forbidden_files)
                    units.append({
                        "inf_name": fn,
                        "inf_stem": pm["inf_stem"],
                        "inf_names": [fn],
                        "driver_class": pm["driver_class"],
                        "driver_classes": [pm["driver_class"]] if pm.get("driver_class") else [],
                        "class_guid": pm.get("class_guid", ""),
                        "class_guids": [pm["class_guid"]] if pm.get("class_guid") else [],
                        "catalog_files": list(pm.get("catalog_files") or []),
                        "dch_role": pm.get("dch_role") or _get_dch_role(pm.get("driver_class", ""), pm.get("class_guid", "")),
                        "provider": pm["provider"],
                        "driver_ver": pm["driver_ver"],
                        "driver_date": pm["driver_date"],
                        "hwids": pm["hwids"],
                        "component_ids": list(pm.get("component_ids") or []),
                        "files": u_files,
                    })

        return units

    def _consolidate_manifest_hwid_map_locked(
        self,
        hwid_map: Dict[str, str],
        idx: Dict[str, Any],
        model_brand: str = "",
        valid_pkg_cache: Optional[Dict[str, bool]] = None,
    ) -> Dict[str, str]:
        """
        Sažima `hwid_map` jednog manifesta tako da za isti `inf_name` (npr. stara i nova
        verzija `iigd_dch.inf` ili `netwtw14.inf`) kada dele HWID ili `(provider, driver_class)`
        ostane samo 1 aktuelni pobednik (IMP-97).
        Dodatno (IMP-134/135/136): odbacuje nevalidne HWID ključeve (`*physical`...), blokirane
        firmware pakete iz svih izvora, non-base (`extension`/`software_component`) pakete i
        cross-OEM pakete za poznat `model_brand`.
        """
        pkgs = idx.get("packages", {})
        cleaned: Dict[str, str] = {}
        pid_ok_cache: Dict[str, bool] = {}
        for hw_l, pid in hwid_map.items():
            if not is_valid_pool_hwid(hw_l) or str(hw_l).lower().startswith("swc\\"):
                continue
            ok_pid = pid_ok_cache.get(pid)
            if ok_pid is None:
                pmeta = pkgs.get(pid)
                if not pmeta:
                    ok_pid = False
                else:
                    if valid_pkg_cache is not None and pid in valid_pkg_cache:
                        base_ok = bool(valid_pkg_cache[pid])
                    else:
                        pdir = os.path.join(self.packages_dir, pid)
                        base_ok = (
                            not os.path.islink(pdir)
                            and os.path.isdir(pdir)
                            and not is_blocked_firmware_package(pmeta, pdir)
                        )
                        if valid_pkg_cache is not None:
                            valid_pkg_cache[pid] = base_ok
                    if not base_ok:
                        ok_pid = False
                    elif _get_pkg_dch_role(pmeta) != "base":
                        ok_pid = False
                    elif model_brand and not _is_pkg_compatible_with_oem_brand(pmeta, model_brand):
                        ok_pid = False
                    else:
                        ok_pid = True
                pid_ok_cache[pid] = ok_pid
            if ok_pid:
                cleaned[hw_l] = pid

        # Grupisanje po inf_name.lower() za otkrivanje istorijskih duplikata verzija istog INF-a
        by_inf: Dict[str, List[str]] = {}
        for pid in set(cleaned.values()):
            pmeta = pkgs.get(pid) or {}
            inf_k = os.path.basename(str(pmeta.get("inf_name") or "").strip()).lower()
            if inf_k:
                by_inf.setdefault(inf_k, []).append(pid)

        dropped_pids = set()
        redirect_pid: Dict[str, str] = {}
        for inf_k, pids in by_inf.items():
            if len(pids) <= 1:
                continue
            # Izaberi najboljeg pobednika među paketima istog inf_name
            best_pid = pids[0]
            for cand_pid in pids[1:]:
                if self._is_package_better(pkgs[cand_pid], pkgs[best_pid]):
                    best_pid = cand_pid
            best_meta = pkgs[best_pid]
            best_hw_set = {str(h).lower() for h in (best_meta.get("hwids") or [])}
            best_prov_cls = (
                str(best_meta.get("provider") or "").strip().lower(),
                str(best_meta.get("driver_class") or "").strip().lower(),
            )
            for other_pid in pids:
                if other_pid == best_pid:
                    continue
                other_meta = pkgs[other_pid]
                other_hw_set = {str(h).lower() for h in (other_meta.get("hwids") or [])}
                other_prov_cls = (
                    str(other_meta.get("provider") or "").strip().lower(),
                    str(other_meta.get("driver_class") or "").strip().lower(),
                )
                shares_hwid = bool(best_hw_set & other_hw_set)
                same_identity = bool(best_prov_cls[0] and best_prov_cls == other_prov_cls)
                if shares_hwid or same_identity:
                    dropped_pids.add(other_pid)
                    redirect_pid[other_pid] = best_pid

        if not dropped_pids:
            return cleaned

        consolidated: Dict[str, str] = {}
        target_hw_sets: Dict[str, set] = {}
        for hw_l, pid in cleaned.items():
            if pid not in dropped_pids:
                consolidated[hw_l] = pid
                continue
            target_pid = redirect_pid[pid]
            target_hw_set = target_hw_sets.get(target_pid)
            if target_hw_set is None:
                target_hw_set = {str(h).lower() for h in (pkgs[target_pid].get("hwids") or [])}
                target_hw_sets[target_pid] = target_hw_set
            if hw_l in target_hw_set:
                consolidated[hw_l] = target_pid
            # Zastareli HWID koji više ne postoji ni u novoj verziji istog INF-a biva izbačen
        return consolidated

    def ingest_directory(
        self,
        extracted_dir: str,
        source: str = "harvest",
        model: Optional[str] = None,
        manufacturer: str = "",
        oem_meta: Optional[Dict[str, Any]] = None,
        os_build: str = "",
    ) -> Dict[str, Any]:
        """
        Indeksira i deduplikuje sve validne .inf drajver pakete iz već raspakovanog direktorijuma.
        """
        src_norm = str(source or "harvest").strip().lower()
        if src_norm not in _SOURCE_PRIORITY:
            src_norm = "harvest"

        norm_build = (
            _normalize_os_build(os_build)
            or _normalize_os_build((oem_meta or {}).get("os_build"))
            or _detect_os_build_from_dir(extracted_dir)
        )

        clean_model = None
        if model and str(model).strip():
            try:
                cand_m = self._manifest_key(str(model))
                if not is_generic_model_pack_name(cand_m):
                    clean_model = cand_m
            except ValueError:
                clean_model = None

        ingest_model_brand = _detect_model_oem_brand(str(model or clean_model or ""), manufacturer)
        units = self._discover_package_units(extracted_dir)
        prepared_units: List[Tuple[Dict[str, Any], List[Tuple[str, str, str, int]]]] = []
        rejected_events: List[Dict[str, Any]] = []

        for unit in units:
            # IMP-134 (Opcija A): Blokiraj Class=Firmware, Firmware ClassGuid, UEFI\RES_* i firmware/CFU
            # INF/Catalog obrasce iz SVIH izvora (harvest, oem_pack i ms_catalog)!
            unit_inf_names = list(unit.get("inf_names") or [unit["inf_name"]])
            unit_classes = list(unit.get("driver_classes") or ([unit["driver_class"]] if unit.get("driver_class") else []))
            unit_guids = list(unit.get("class_guids") or ([unit["class_guid"]] if unit.get("class_guid") else []))
            unit_cats = list(unit.get("catalog_files") or [])
            unit_hwids = list(unit.get("hwids") or [])
            file_infs = [os.path.basename(rel_p) for rel_p, _ in unit["files"] if rel_p.lower().endswith(".inf")]
            file_cats = [os.path.basename(rel_p) for rel_p, _ in unit["files"] if rel_p.lower().endswith(".cat")]
            blocked_fw = (
                is_blocked_firmware_inf(
                    unit["inf_name"],
                    unit["driver_class"],
                    class_guid=str(unit.get("class_guid") or ""),
                    catalog_files=(unit_cats + file_cats),
                    hwids=unit_hwids,
                )
                or any(is_blocked_firmware_inf("", c) for c in unit_classes)
                or any(is_blocked_firmware_inf("", "", class_guid=g) for g in unit_guids)
                or any(is_blocked_firmware_inf(fn, "") for fn in (unit_inf_names + file_infs))
            )
            if blocked_fw:
                rejected_events.append({
                    "inf_name": unit["inf_name"],
                    "driver_class": unit.get("driver_class", ""),
                    "class_guid": unit.get("class_guid", ""),
                    "reason": "blocked_firmware_or_cfu",
                    "source": src_norm,
                    "os_build": norm_build,
                    "timestamp": datetime.now().isoformat(),
                })
                continue

            accepted_files: List[Tuple[str, str, str, int]] = []
            has_forbidden = False
            has_cat = False
            total_size = 0
            inf_sha256 = ""

            for rel_p, full_p in unit["files"]:
                lower_rel = rel_p.lower()
                if lower_rel.endswith(FORBIDDEN_DRIVER_EXTENSIONS):
                    has_forbidden = True
                    continue
                if lower_rel.endswith(".cat"):
                    has_cat = True
                try:
                    sz = os.path.getsize(full_p)
                    fsha = _file_sha256(full_p)
                except OSError:
                    continue
                if os.path.basename(lower_rel) == str(unit["inf_name"]).lower():
                    inf_sha256 = fsha
                accepted_files.append((rel_p, full_p, fsha, sz))
                total_size += sz

            # Nepotpisan paket sa zabranjenim skriptama se u potpunosti odbacuje
            if has_forbidden and not has_cat:
                rejected_events.append({
                    "inf_name": unit["inf_name"],
                    "reason": "unsigned_with_forbidden_script",
                    "source": src_norm,
                    "timestamp": datetime.now().isoformat(),
                })
                continue

            if not accepted_files:
                continue

            # Deterministički content hash celog paketa
            hasher = hashlib.sha256()
            for rel_p, _, fsha, sz in sorted(accepted_files, key=lambda x: x[0].lower()):
                hasher.update(f"{rel_p.lower()}|{fsha}|{sz}\n".encode("utf-8"))
            pkg_sha256 = hasher.hexdigest()

            dch_role = unit.get("dch_role") or _get_dch_role(unit.get("driver_class", ""), unit.get("class_guid", ""))
            valid_hwids = [h for h in unit["hwids"] if is_valid_pool_hwid(h)]
            cand_meta = {
                "pkg_id": pkg_sha256,
                "inf_name": unit["inf_name"],
                "inf_stem": unit["inf_stem"],
                "inf_names": list(unit.get("inf_names") or [unit["inf_name"]]),
                "inf_sha256": inf_sha256,
                "driver_class": unit["driver_class"],
                "driver_classes": list(unit.get("driver_classes") or ([unit["driver_class"]] if unit.get("driver_class") else [])),
                "class_guid": str(unit.get("class_guid") or ""),
                "class_guids": list(unit.get("class_guids") or ([unit["class_guid"]] if unit.get("class_guid") else [])),
                "catalog_files": list(unit.get("catalog_files") or []),
                "dch_role": dch_role,
                "provider": unit["provider"],
                "driver_ver": unit["driver_ver"],
                "driver_date": unit["driver_date"],
                "has_cat": has_cat,
                "hwids": valid_hwids,
                "component_ids": list(unit.get("component_ids") or []),
                "size_bytes": total_size,
                "file_count": len(accepted_files),
                "sources": [src_norm],
                "os_build": norm_build,
                "os_builds": [norm_build] if norm_build else [],
            }
            prepared_units.append((cand_meta, accepted_files))

        added_count = 0
        dedup_hits = 0
        dedup_saved_bytes = 0
        older_skipped = 0
        rejected_count = len(rejected_events)
        upgraded_hwids = 0
        manifest_pkg_candidates: List[Tuple[str, Dict[str, Any]]] = []

        def _is_older_than_winners_locked(idx_map: Dict[str, Any], cand_meta_obj: Dict[str, Any]) -> bool:
            role = _get_pkg_dch_role(cand_meta_obj)
            inf_key = os.path.basename(str(cand_meta_obj.get("inf_name") or "").strip()).lower()
            hw_list = [h for h in (cand_meta_obj.get("hwids") or []) if is_valid_pool_hwid(h)]
            cid_list = cand_meta_obj.get("component_ids") or []
            cand_brand = _detect_package_oem_brand(cand_meta_obj)
            eff_brand = cand_brand or ingest_model_brand

            def _win_blocks_cand(win_meta: Dict[str, Any], require_base: bool = False) -> bool:
                if is_blocked_firmware_package(win_meta):
                    return False
                if require_base and _get_pkg_dch_role(win_meta) != "base":
                    return False
                # IMP-136: Paket drugog OEM brenda nikada ne sme potisnuti unos paketa za naš OEM/model
                if eff_brand and not _is_pkg_compatible_with_oem_brand(win_meta, eff_brand):
                    return False
                win_brand = _detect_package_oem_brand(win_meta)
                if cand_brand and win_brand and win_brand != cand_brand:
                    return False
                if cand_brand and not win_brand:
                    return False
                return not self._is_package_better(cand_meta_obj, win_meta)

            if role == "extension":
                if not hw_list:
                    return False
                ext_index = idx_map.get("dch_extensions", {})
                for hw_item in hw_list:
                    win_pid = (ext_index.get(hw_item.lower()) or {}).get(inf_key)
                    if not win_pid or win_pid not in idx_map["packages"]:
                        return False
                    win_meta = idx_map["packages"][win_pid]
                    if norm_build and src_norm == "harvest" and not _is_pkg_compatible_with_os_build(win_meta, norm_build):
                        return False
                    if not _win_blocks_cand(win_meta, require_base=False):
                        return False
                return True

            if role == "software_component":
                comp_keys = list(cid_list) or [h for h in hw_list if str(h).upper().startswith("SWC\\")]
                if not comp_keys and not hw_list:
                    return False
                comp_index = idx_map.get("dch_components", {})
                for ck in comp_keys:
                    win_pid = (comp_index.get(ck.lower()) or {}).get(inf_key)
                    if not win_pid or win_pid not in idx_map["packages"]:
                        return False
                    win_meta = idx_map["packages"][win_pid]
                    if norm_build and src_norm == "harvest" and not _is_pkg_compatible_with_os_build(win_meta, norm_build):
                        return False
                    if not _win_blocks_cand(win_meta, require_base=False):
                        return False
                if not comp_keys and hw_list:
                    ext_index = idx_map.get("dch_extensions", {})
                    for hw_item in hw_list:
                        win_pid = (ext_index.get(hw_item.lower()) or {}).get(inf_key)
                        if not win_pid or win_pid not in idx_map["packages"]:
                            return False
                        if not _win_blocks_cand(idx_map["packages"][win_pid], require_base=False):
                            return False
                return True

            if not hw_list:
                return False
            build_winners = (idx_map.get("hwid_winners_by_build") or {}).get(norm_build, {}) if (norm_build and src_norm == "harvest") else None
            for hw_item in hw_list:
                hw_l = hw_item.lower()
                if hw_l.startswith("swc\\"):
                    continue
                if build_winners is not None:
                    win_pid = build_winners.get(hw_l)
                    if not win_pid or win_pid not in idx_map["packages"]:
                        glob_pid = idx_map["hwid_winners"].get(hw_l)
                        if glob_pid and glob_pid in idx_map["packages"]:
                            gmeta = idx_map["packages"][glob_pid]
                            if (
                                "oem_pack" in (gmeta.get("sources") or [])
                                and gmeta.get("has_cat")
                                and _win_blocks_cand(gmeta, require_base=True)
                            ):
                                continue
                        return False
                    if not _win_blocks_cand(idx_map["packages"][win_pid], require_base=True):
                        return False
                else:
                    win_pid = idx_map["hwid_winners"].get(hw_l)
                    if not win_pid or win_pid not in idx_map["packages"]:
                        return False
                    if not _win_blocks_cand(idx_map["packages"][win_pid], require_base=True):
                        return False
            return True

        def _stage_package_files(pkg_id: str, files_spec: List[Tuple[str, str, str, int]]) -> str:
            tmp_dir = os.path.join(self.packages_dir, f".tmp-{pkg_id}-{uuid.uuid4().hex[:8]}")
            try:
                os.makedirs(tmp_dir, exist_ok=True)
                real_tmp = os.path.realpath(tmp_dir)
                for rel_p, src_fp, _, _ in files_spec:
                    dst_fp = os.path.realpath(os.path.join(tmp_dir, rel_p))
                    if os.path.commonpath([real_tmp, dst_fp]) != real_tmp:
                        raise ValueError(f"Nevalidna relativna putanja u paketu: {rel_p}")
                    os.makedirs(os.path.dirname(dst_fp), exist_ok=True)
                    shutil.copy2(src_fp, dst_fp)
                return tmp_dir
            except Exception:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

        def _register_pkg_in_index_locked(idx_map: Dict[str, Any], pkg_id: str, meta_obj: Dict[str, Any]) -> int:
            local_upgrades = 0
            if is_blocked_firmware_package(meta_obj):
                return 0
            role = _get_pkg_dch_role(meta_obj)
            inf_key = os.path.basename(str(meta_obj.get("inf_name") or "").strip()).lower()
            hw_list = [h for h in (meta_obj.get("hwids") or []) if is_valid_pool_hwid(h)]
            cid_list = meta_obj.get("component_ids") or []

            if role == "extension":
                ext_idx = idx_map.setdefault("dch_extensions", {})
                for hw in hw_list:
                    hw_l = hw.lower()
                    if hw_l.startswith("swc\\"):
                        continue
                    bucket = ext_idx.setdefault(hw_l, {})
                    cur_id = bucket.get(inf_key)
                    if (
                        not cur_id
                        or cur_id not in idx_map["packages"]
                        or is_blocked_firmware_package(idx_map["packages"][cur_id])
                        or (cur_id != pkg_id and self._is_package_better(meta_obj, idx_map["packages"][cur_id]))
                    ):
                        bucket[inf_key] = pkg_id
                        local_upgrades += 1
                return local_upgrades

            if role == "software_component":
                comp_idx = idx_map.setdefault("dch_components", {})
                for cid in cid_list:
                    cid_l = cid.lower()
                    bucket = comp_idx.setdefault(cid_l, {})
                    cur_id = bucket.get(inf_key)
                    if (
                        not cur_id
                        or cur_id not in idx_map["packages"]
                        or is_blocked_firmware_package(idx_map["packages"][cur_id])
                        or (cur_id != pkg_id and self._is_package_better(meta_obj, idx_map["packages"][cur_id]))
                    ):
                        bucket[inf_key] = pkg_id
                        local_upgrades += 1
                ext_idx = idx_map.setdefault("dch_extensions", {})
                for hw in hw_list:
                    if str(hw).upper().startswith("SWC\\"):
                        continue
                    hw_l = hw.lower()
                    bucket = ext_idx.setdefault(hw_l, {})
                    cur_id = bucket.get(inf_key)
                    if (
                        not cur_id
                        or cur_id not in idx_map["packages"]
                        or is_blocked_firmware_package(idx_map["packages"][cur_id])
                        or (cur_id != pkg_id and self._is_package_better(meta_obj, idx_map["packages"][cur_id]))
                    ):
                        bucket[inf_key] = pkg_id
                        local_upgrades += 1
                return local_upgrades

            # IMP-135: Strogo samo dch_role == "base" sme ući u hwid_winners i hwid_winners_by_build!
            if role != "base":
                return 0

            for hw in hw_list:
                hw_l = hw.lower()
                if hw_l.startswith("swc\\"):
                    continue
                cur_win_id = idx_map["hwid_winners"].get(hw_l)
                cur_invalid = (
                    not cur_win_id
                    or cur_win_id not in idx_map["packages"]
                    or is_blocked_firmware_package(idx_map["packages"][cur_win_id])
                    or _get_pkg_dch_role(idx_map["packages"][cur_win_id]) != "base"
                )
                if cur_invalid:
                    idx_map["hwid_winners"][hw_l] = pkg_id
                    local_upgrades += 1
                elif cur_win_id != pkg_id:
                    if self._is_package_better(meta_obj, idx_map["packages"][cur_win_id]):
                        idx_map["hwid_winners"][hw_l] = pkg_id
                        local_upgrades += 1

                if norm_build:
                    bmap = idx_map.setdefault("hwid_winners_by_build", {}).setdefault(norm_build, {})
                    cur_b_id = bmap.get(hw_l)
                    if (
                        not cur_b_id
                        or cur_b_id not in idx_map["packages"]
                        or is_blocked_firmware_package(idx_map["packages"][cur_b_id])
                        or _get_pkg_dch_role(idx_map["packages"][cur_b_id]) != "base"
                        or (cur_b_id != pkg_id and self._is_package_better(meta_obj, idx_map["packages"][cur_b_id]))
                    ):
                        bmap[hw_l] = pkg_id
            return local_upgrades

        # Faza A (kratki lock): odredi koje nove pakete uopšte treba kopirati na disk
        to_copy: List[Tuple[str, List[Tuple[str, str, str, int]]]] = []
        queued_pids = set()
        with self.lock:
            idx_ro = self._ensure_index_loaded()
            for cand_meta, accepted_files in prepared_units:
                pkg_sha256 = cand_meta["pkg_id"]
                if pkg_sha256 in queued_pids:
                    continue
                existing_pkg = idx_ro["packages"].get(pkg_sha256)
                pkg_target_dir = os.path.join(self.packages_dir, pkg_sha256)
                if existing_pkg and os.path.isdir(pkg_target_dir):
                    continue
                if _is_older_than_winners_locked(idx_ro, cand_meta):
                    continue
                queued_pids.add(pkg_sha256)
                to_copy.append((pkg_sha256, accepted_files))

        # Faza B (VAN self.lock): teško kopiranje fajlova u .tmp-* direktorijume
        staged_dirs: Dict[str, str] = {}
        try:
            for pkg_sha256, accepted_files in to_copy:
                staged_dirs[pkg_sha256] = _stage_package_files(pkg_sha256, accepted_files)

            # Faza C (kratki lock): atomični os.replace + upis metapodataka/manifesta/indeksa
            with self.lock:
                try:
                    idx = self._ensure_index_loaded()
                    if rejected_events:
                        idx["rejected_packages"].extend(rejected_events)
                        idx["rejected_packages"] = idx["rejected_packages"][-200:]

                    for cand_meta, accepted_files in prepared_units:
                        pkg_sha256 = cand_meta["pkg_id"]
                        total_size = cand_meta["size_bytes"]
                        existing_pkg = idx["packages"].get(pkg_sha256)
                        pkg_target_dir = os.path.join(self.packages_dir, pkg_sha256)

                        if existing_pkg and os.path.isdir(pkg_target_dir):
                            leftover = staged_dirs.pop(pkg_sha256, None)
                            if leftover:
                                shutil.rmtree(leftover, ignore_errors=True)
                            # Potpuni CAS pogodak -> 0 B kopiranja!
                            dedup_hits += 1
                            dedup_saved_bytes += total_size
                            if src_norm not in existing_pkg.get("sources", []):
                                existing_pkg.setdefault("sources", []).append(src_norm)
                            if norm_build:
                                b_list = existing_pkg.setdefault("os_builds", [])
                                if norm_build not in b_list:
                                    b_list.append(norm_build)
                                existing_pkg["os_build"] = norm_build
                            if cand_meta.get("component_ids") and not existing_pkg.get("component_ids"):
                                existing_pkg["component_ids"] = list(cand_meta["component_ids"])
                            if not existing_pkg.get("dch_role"):
                                existing_pkg["dch_role"] = cand_meta.get("dch_role", "base")
                            if cand_meta.get("inf_sha256") and not existing_pkg.get("inf_sha256"):
                                existing_pkg["inf_sha256"] = cand_meta["inf_sha256"]
                            existing_pkg["last_seen"] = datetime.now().isoformat()
                            upgraded_hwids += _register_pkg_in_index_locked(idx, pkg_sha256, existing_pkg)
                            manifest_pkg_candidates.append((pkg_sha256, existing_pkg))
                            continue

                        # Proveri da li je paket strogo stariji od već postojećih pobednika za SVE svoje HWID-ove
                        hwids_list = cand_meta["hwids"]
                        if _is_older_than_winners_locked(idx, cand_meta):
                            leftover = staged_dirs.pop(pkg_sha256, None)
                            if leftover:
                                shutil.rmtree(leftover, ignore_errors=True)
                            older_skipped += 1
                            idx["stats"]["older_skipped_count"] = int(idx["stats"].get("older_skipped_count", 0)) + 1
                            # U manifest modela i dalje možemo uvezati OEM-kompatibilne pobednike iz pool-a za iste HWID-ove
                            role_c = _get_pkg_dch_role(cand_meta)
                            inf_k_c = os.path.basename(str(cand_meta.get("inf_name") or "").strip()).lower()
                            if role_c == "extension":
                                for hw in hwids_list:
                                    win_id = (idx.get("dch_extensions", {}).get(hw.lower()) or {}).get(inf_k_c)
                                    if (
                                        win_id
                                        and win_id in idx["packages"]
                                        and not is_blocked_firmware_package(idx["packages"][win_id])
                                        and _is_pkg_compatible_with_oem_brand(idx["packages"][win_id], ingest_model_brand)
                                    ):
                                        manifest_pkg_candidates.append((win_id, idx["packages"][win_id]))
                            elif role_c == "software_component":
                                for cid in (cand_meta.get("component_ids") or []):
                                    win_id = (idx.get("dch_components", {}).get(cid.lower()) or {}).get(inf_k_c)
                                    if (
                                        win_id
                                        and win_id in idx["packages"]
                                        and not is_blocked_firmware_package(idx["packages"][win_id])
                                        and _is_pkg_compatible_with_oem_brand(idx["packages"][win_id], ingest_model_brand)
                                    ):
                                        manifest_pkg_candidates.append((win_id, idx["packages"][win_id]))
                            else:
                                for hw in hwids_list:
                                    win_id = idx["hwid_winners"].get(hw.lower())
                                    if (
                                        win_id
                                        and win_id in idx["packages"]
                                        and not is_blocked_firmware_package(idx["packages"][win_id])
                                        and _get_pkg_dch_role(idx["packages"][win_id]) == "base"
                                        and _is_pkg_compatible_with_oem_brand(idx["packages"][win_id], ingest_model_brand)
                                    ):
                                        manifest_pkg_candidates.append((win_id, idx["packages"][win_id]))
                            continue

                        tmp_pkg_dir = staged_dirs.pop(pkg_sha256, None)
                        if tmp_pkg_dir is None:
                            tmp_pkg_dir = _stage_package_files(pkg_sha256, accepted_files)

                        if os.path.isdir(pkg_target_dir):
                            shutil.rmtree(tmp_pkg_dir, ignore_errors=True)
                        else:
                            os.replace(tmp_pkg_dir, pkg_target_dir)

                        now_iso = datetime.now().isoformat()
                        stored_meta = dict(cand_meta)
                        stored_meta["first_seen"] = now_iso
                        stored_meta["last_seen"] = now_iso
                        idx["packages"][pkg_sha256] = stored_meta
                        added_count += 1

                        upgraded_hwids += _register_pkg_in_index_locked(idx, pkg_sha256, stored_meta)
                        manifest_pkg_candidates.append((pkg_sha256, stored_meta))

                    idx["stats"]["dedup_hits"] = int(idx["stats"].get("dedup_hits", 0)) + dedup_hits
                    idx["stats"]["dedup_saved_bytes"] = int(idx["stats"].get("dedup_saved_bytes", 0)) + dedup_saved_bytes
                    idx["stats"]["ingests_count"] = int(idx["stats"].get("ingests_count", 0)) + 1

                    # Ažuriranje Model Manifesta (bez duplikata, bez firmware harvest bloat-a i sa DCH/OS-build mapama!)
                    if clean_model:
                        manifest = self._load_manifest_locked(clean_model) or {
                            "model": clean_model,
                            "raw_model": str(model or clean_model),
                            "manufacturer": manufacturer or detect_oem_vendor(manufacturer, str(model or "")),
                            "updated_at": datetime.now().isoformat(),
                            "sources": [],
                            "os_builds": [],
                            "oem_pack": None,
                            "hwid_map": {},
                            "hwid_map_by_build": {},
                            "dch_hwid_map": {},
                            "component_map": {},
                            "packages": [],
                            "total_bytes": 0,
                        }
                        if manufacturer and not manifest.get("manufacturer"):
                            manifest["manufacturer"] = manufacturer
                        if oem_meta:
                            manifest["oem_pack"] = {
                                "package_id": oem_meta.get("package_id"),
                                "package_name": oem_meta.get("package_name"),
                                "version": oem_meta.get("version"),
                                "release_date": oem_meta.get("release_date"),
                                "os": oem_meta.get("os"),
                                "download_url": oem_meta.get("download_url"),
                                "ingested_at": datetime.now().isoformat(),
                            }
                        m_sources = set(manifest.get("sources") or [])
                        m_sources.add(src_norm)
                        manifest["sources"] = sorted(m_sources)

                        m_builds = set(manifest.get("os_builds") or [])
                        if norm_build:
                            m_builds.add(norm_build)
                        manifest["os_builds"] = sorted(b for b in m_builds if b)

                        hwid_map: Dict[str, str] = dict(manifest.get("hwid_map") or {})
                        hwid_map_by_build: Dict[str, Dict[str, str]] = {
                            str(bk): dict(bv)
                            for bk, bv in (manifest.get("hwid_map_by_build") or {}).items()
                            if isinstance(bv, dict)
                        }
                        dch_hwid_map: Dict[str, Dict[str, str]] = {
                            str(hk): dict(hv)
                            for hk, hv in (manifest.get("dch_hwid_map") or {}).items()
                            if isinstance(hv, dict)
                        }
                        component_map: Dict[str, Dict[str, str]] = {
                            str(ck): dict(cv)
                            for ck, cv in (manifest.get("component_map") or {}).items()
                            if isinstance(cv, dict)
                        }
                        no_hwid_pkgs: List[str] = []

                        model_brand = _detect_model_oem_brand(
                            str(model or clean_model or ""),
                            manufacturer or str(manifest.get("manufacturer") or ""),
                        )

                        # Uključi postojeće pakete bez HWID-ova/ComponentID-ova ako i dalje postoje u pool-u
                        for old_pid in (manifest.get("packages") or []):
                            pmeta = idx["packages"].get(old_pid)
                            if (
                                pmeta
                                and not pmeta.get("hwids")
                                and not pmeta.get("component_ids")
                                and not is_blocked_firmware_package(pmeta)
                                and _is_pkg_compatible_with_oem_brand(pmeta, model_brand)
                            ):
                                no_hwid_pkgs.append(old_pid)

                        for cand_pid, cand_pmeta in manifest_pkg_candidates:
                            if is_blocked_firmware_package(cand_pmeta):
                                continue
                            # IMP-136: Stroga OEM izolacija — ne ubacuj paket tuđeg OEM brenda u manifest modela
                            if model_brand and not _is_pkg_compatible_with_oem_brand(cand_pmeta, model_brand):
                                continue
                            role_c = _get_pkg_dch_role(cand_pmeta)
                            inf_k_c = os.path.basename(str(cand_pmeta.get("inf_name") or "").strip()).lower()
                            p_hwids = [h for h in (cand_pmeta.get("hwids") or []) if is_valid_pool_hwid(h)]
                            p_cids = cand_pmeta.get("component_ids") or []

                            if role_c == "extension":
                                for hw in p_hwids:
                                    hw_l = hw.lower()
                                    if hw_l.startswith("swc\\"):
                                        continue
                                    bucket = dch_hwid_map.setdefault(hw_l, {})
                                    cur_e_id = bucket.get(inf_k_c)
                                    best_id = cand_pid
                                    if cur_e_id and cur_e_id in idx["packages"]:
                                        if not self._is_package_better(cand_pmeta, idx["packages"][cur_e_id]):
                                            best_id = cur_e_id
                                    bucket[inf_k_c] = best_id
                                continue

                            if role_c == "software_component":
                                for cid in p_cids:
                                    cid_l = cid.lower()
                                    bucket = component_map.setdefault(cid_l, {})
                                    cur_c_id = bucket.get(inf_k_c)
                                    best_id = cand_pid
                                    if cur_c_id and cur_c_id in idx["packages"]:
                                        if not self._is_package_better(cand_pmeta, idx["packages"][cur_c_id]):
                                            best_id = cur_c_id
                                    bucket[inf_k_c] = best_id
                                for hw in p_hwids:
                                    if str(hw).upper().startswith("SWC\\"):
                                        continue
                                    hw_l = hw.lower()
                                    bucket = dch_hwid_map.setdefault(hw_l, {})
                                    cur_e_id = bucket.get(inf_k_c)
                                    best_id = cand_pid
                                    if cur_e_id and cur_e_id in idx["packages"]:
                                        if not self._is_package_better(cand_pmeta, idx["packages"][cur_e_id]):
                                            best_id = cur_e_id
                                    bucket[inf_k_c] = best_id
                                continue

                            # IMP-135: Samo Base paket ide u hwid_map / hwid_map_by_build
                            if role_c != "base":
                                continue

                            if not p_hwids:
                                if cand_pid not in no_hwid_pkgs:
                                    no_hwid_pkgs.append(cand_pid)
                                continue

                            for hw in p_hwids:
                                hw_l = hw.lower()
                                if hw_l.startswith("swc\\"):
                                    continue
                                # Biraj pobednika između postojećeg u manifestu i novog kandidata za ovaj model
                                best_id = cand_pid
                                best_meta = cand_pmeta
                                cur_m_id = hwid_map.get(hw_l)
                                if (
                                    cur_m_id
                                    and cur_m_id in idx["packages"]
                                    and not is_blocked_firmware_package(idx["packages"][cur_m_id])
                                    and _get_pkg_dch_role(idx["packages"][cur_m_id]) == "base"
                                    and _is_pkg_compatible_with_oem_brand(idx["packages"][cur_m_id], model_brand)
                                ):
                                    if not self._is_package_better(best_meta, idx["packages"][cur_m_id]):
                                        best_id = cur_m_id
                                        best_meta = idx["packages"][cur_m_id]
                                # Globalni hwid_winner sme nadograditi samo ako je OEM-kompatibilan Base
                                # i ne gazi specifični paket istog OEM brenda!
                                glob_w_id = idx["hwid_winners"].get(hw_l)
                                if (
                                    glob_w_id
                                    and glob_w_id in idx["packages"]
                                    and not is_blocked_firmware_package(idx["packages"][glob_w_id])
                                    and _get_pkg_dch_role(idx["packages"][glob_w_id]) == "base"
                                    and _is_pkg_compatible_with_oem_brand(idx["packages"][glob_w_id], model_brand)
                                ):
                                    best_brand = _detect_package_oem_brand(best_meta)
                                    glob_brand = _detect_package_oem_brand(idx["packages"][glob_w_id])
                                    if (not best_brand or glob_brand == best_brand) and self._is_package_better(idx["packages"][glob_w_id], best_meta):
                                        best_id = glob_w_id
                                        best_meta = idx["packages"][glob_w_id]
                                hwid_map[hw_l] = best_id

                                if norm_build:
                                    bmap = hwid_map_by_build.setdefault(norm_build, {})
                                    b_best = cand_pid
                                    cur_b_id = bmap.get(hw_l)
                                    if (
                                        cur_b_id
                                        and cur_b_id in idx["packages"]
                                        and not is_blocked_firmware_package(idx["packages"][cur_b_id])
                                        and _get_pkg_dch_role(idx["packages"][cur_b_id]) == "base"
                                        and _is_pkg_compatible_with_oem_brand(idx["packages"][cur_b_id], model_brand)
                                    ):
                                        if not self._is_package_better(cand_pmeta, idx["packages"][cur_b_id]):
                                            b_best = cur_b_id
                                    bmap[hw_l] = b_best

                        hwid_map = self._consolidate_manifest_hwid_map_locked(hwid_map, idx, model_brand=model_brand)
                        for bk in list(hwid_map_by_build.keys()):
                            hwid_map_by_build[bk] = self._consolidate_manifest_hwid_map_locked(
                                hwid_map_by_build[bk], idx, model_brand=model_brand
                            )

                        unique_pids: List[str] = []
                        seen_pids = set()
                        all_ref_pids: List[str] = list(hwid_map.values())
                        for bmap in hwid_map_by_build.values():
                            all_ref_pids.extend(bmap.values())
                        for bucket in dch_hwid_map.values():
                            all_ref_pids.extend(bucket.values())
                        for bucket in component_map.values():
                            all_ref_pids.extend(bucket.values())
                        all_ref_pids.extend(no_hwid_pkgs)

                        for pid in all_ref_pids:
                            if (
                                pid in idx["packages"]
                                and pid not in seen_pids
                                and not is_blocked_firmware_package(idx["packages"][pid])
                                and _is_pkg_compatible_with_oem_brand(idx["packages"][pid], model_brand)
                            ):
                                seen_pids.add(pid)
                                unique_pids.append(pid)

                        manifest["hwid_map"] = hwid_map
                        manifest["hwid_map_by_build"] = hwid_map_by_build
                        manifest["dch_hwid_map"] = dch_hwid_map
                        manifest["component_map"] = component_map
                        manifest["packages"] = unique_pids
                        manifest["package_count"] = len(unique_pids)
                        manifest["total_bytes"] = sum(int(idx["packages"][pid].get("size_bytes") or 0) for pid in unique_pids)
                        manifest["updated_at"] = datetime.now().isoformat()
                        self._save_manifest_locked(clean_model, manifest)

                    self._save_index_locked(idx)
                except Exception:
                    self._index_cache = None
                    self._index_cache_sig = None
                    raise
        finally:
            for leftover_dir in list(staged_dirs.values()):
                shutil.rmtree(leftover_dir, ignore_errors=True)

        return {
            "status": "ok",
            "source": src_norm,
            "model": clean_model,
            "os_build": norm_build,
            "units_discovered": len(units),
            "packages_added": added_count,
            "dedup_hits": dedup_hits,
            "dedup_saved_bytes": dedup_saved_bytes,
            "older_skipped": older_skipped,
            "rejected_count": rejected_count,
            "upgraded_hwids": upgraded_hwids,
        }

    def ingest_archive(
        self,
        archive_path: str,
        source: str = "harvest",
        model: Optional[str] = None,
        manufacturer: str = "",
        oem_meta: Optional[Dict[str, Any]] = None,
        os_build: str = "",
    ) -> Dict[str, Any]:
        """Bezbedno raspakuje arhivu u temp direktorijum, ingestuje je u CAS Pool i briše temp."""
        if not os.path.isfile(archive_path):
            raise FileNotFoundError(f"Arhiva ne postoji: {archive_path}")
        tmp_dir = tempfile.mkdtemp(prefix="wis-pool-extract-")
        try:
            _extract_archive_safely(archive_path, tmp_dir)
            return self.ingest_directory(
                tmp_dir,
                source=source,
                model=model,
                manufacturer=manufacturer,
                oem_meta=oem_meta,
                os_build=os_build,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def refresh_stale_oem_catalogs(self, max_age_hours: Optional[float] = None) -> Dict[str, Any]:
        """
        Proverava status OEM kataloga (TIER1_OEM_VENDORS) i osvežava one koji su ne-sinhronizovani ili stariji od
        `max_age_hours` (podrazumevano 72h). Greške pojedinačnih vendora ne prekidaju ostale.
        """
        thresh_h = float(max_age_hours) if max_age_hours is not None else self.oem_catalog_stale_hours
        status_map = self.catalog_mgr.get_catalog_status() or {}
        refreshed: Dict[str, Any] = {}
        for vendor in TIER1_OEM_VENDORS:
            if status_map and vendor not in status_map:
                continue
            info = status_map.get(vendor) or {}
            synced = bool(info.get("synced"))
            age_h = info.get("age_hours")
            is_stale = (not synced) or bool(info.get("stale")) or (age_h is not None and float(age_h) >= thresh_h)
            if not is_stale:
                refreshed[vendor] = {"status": "fresh", "age_hours": age_h}
                continue
            try:
                res = self.catalog_mgr.sync_catalog(vendor, force=True)
                refreshed[vendor] = {"status": "refreshed", "result": res}
            except Exception as ex:
                refreshed[vendor] = {"status": "error", "error": str(ex)}
        self._invalidate_stats_cache()
        return {"status": "ok", "threshold_hours": thresh_h, "vendors": refreshed}

    def ingest_oem_pack(
        self,
        manufacturer: str,
        model: str,
        os_ver: str = "win11",
        system_id: str = "",
        system_sku: str = "",
        force_sync: bool = False,
    ) -> Dict[str, Any]:
        """
        Preuzima zvanični OEM Driver Pack sa kataloga (Tier 1 + Tier 2 drop-in), verifikuje hash,
        raspakuje i ingestuje u Driver Pool uz deduplikaciju i ažuriranje manifesta modela.
        """
        vendor = detect_oem_vendor(manufacturer, model)
        if not vendor:
            return {"status": "unsupported_vendor", "manufacturer": manufacturer, "model": model}

        cat_info = (self.catalog_mgr.get_catalog_status() or {}).get(vendor, {})
        age_h = cat_info.get("age_hours")
        need_sync = (
            force_sync
            or cat_info.get("stale", True)
            or (age_h is not None and float(age_h) >= self.oem_catalog_stale_hours)
        )
        if need_sync:
            try:
                self.catalog_mgr.sync_catalog(vendor, force=force_sync or (age_h is not None and float(age_h) >= self.oem_catalog_stale_hours))
            except Exception as sync_ex:
                # Nastavi ako postoji bar lokalni keš
                if not (self.catalog_mgr.get_catalog_status() or {}).get(vendor, {}).get("synced"):
                    return {"status": "catalog_error", "vendor": vendor, "error": str(sync_ex)}

        entry = self.catalog_mgr.find_driver_pack(
            manufacturer=vendor,
            model=model,
            os_ver=os_ver,
            system_id=system_id,
            system_sku=system_sku,
        )
        if not entry:
            return {"status": "not_found", "vendor": vendor, "model": model}

        # IMP-98 / IMP-106: Ako katalog zapis nema ni lokalni Drop-in fajl ni verifikovan direktni CDN URL,
        # za Microsoft Surface pokušaj dinamički fetch + HTTP HEAD verifikaciju; ako nema, vrati čist dropin_required.
        if not str(entry.get("download_url") or "").strip() and not str(entry.get("local_path") or "").strip():
            if vendor == "microsoft" and entry.get("download_page_url"):
                discovered = discover_surface_msi_entries(
                    entry,
                    timeout=10.0,
                    verify_head=True,
                    allowed_hosts=getattr(self.catalog_mgr, "allowed_hosts", None),
                )
                if discovered:
                    req_bld = _normalize_os_build(os_ver)
                    discovered.sort(
                        key=lambda e: (
                            1 if (req_bld and e.get("os_build") == req_bld) else 0,
                            1 if e.get("arch") == entry.get("arch") else 0,
                            int(e.get("os_feature_rank") or 0),
                            str(e.get("version") or ""),
                        ),
                        reverse=True,
                    )
                    entry = dict(entry)
                    entry.update({
                        "download_url": discovered[0]["download_url"],
                        "package_name": discovered[0]["package_name"],
                        "version": discovered[0].get("version") or entry.get("version", ""),
                        "size_bytes": discovered[0].get("size_bytes") or entry.get("size_bytes", 0),
                    })
            if not str(entry.get("download_url") or "").strip() and not str(entry.get("local_path") or "").strip():
                return {
                    "status": "dropin_required",
                    "vendor": vendor,
                    "model": model,
                    "download_page_url": entry.get("download_page_url") or entry.get("support_page_url") or "",
                    "dropin_hint": entry.get("dropin_hint") or f"<dropin_dir>/{vendor}/{model}/",
                    "oem_entry": {
                        "package_id": entry.get("package_id"),
                        "package_name": entry.get("package_name"),
                        "version": entry.get("version"),
                        "release_date": entry.get("release_date"),
                        "os": entry.get("os"),
                    },
                }

        tmp_dl = tempfile.mkdtemp(prefix="wis-oem-dl-")
        try:
            pkg_file = self.catalog_mgr.download_driver_pack(entry, tmp_dl)
            res = self.ingest_archive(
                pkg_file,
                source="oem_pack",
                model=model,
                manufacturer=vendor,
                oem_meta=entry,
                os_build=str(entry.get("os_build") or ""),
            )
            res["oem_entry"] = {
                "package_id": entry.get("package_id"),
                "package_name": entry.get("package_name"),
                "version": entry.get("version"),
                "release_date": entry.get("release_date"),
                "os": entry.get("os"),
            }
            return res
        finally:
            shutil.rmtree(tmp_dl, ignore_errors=True)

    def _find_manifest_for_model(self, model: Optional[str]) -> Optional[Dict[str, Any]]:
        if not model or not str(model).strip():
            return None
        try:
            clean = self._manifest_key(str(model))
        except ValueError:
            return None
        if is_generic_model_pack_name(clean):
            return None
        with self.lock:
            direct = self._load_manifest_locked(clean)
            if direct:
                return direct
            # Probaj bez prefiksa proizvođača
            no_pref = re.sub(
                r"^(?:lenovo|hp|hewlett[-_ ]packard|dell(?:_inc\.?)?)[_ ]+",
                "",
                clean,
                flags=re.IGNORECASE,
            ).strip("._")
            if no_pref and no_pref != clean:
                cand = self._load_manifest_locked(no_pref)
                if cand:
                    return cand
        return None

    def has_model_manifest(self, model: Optional[str]) -> bool:
        m = self._find_manifest_for_model(model)
        return bool(m and (m.get("packages") or []))

    def has_oem_pack_in_manifest(self, model: Optional[str]) -> bool:
        with self.lock:
            m = self._find_manifest_for_model(model)
            if not m:
                return False
            if m.get("oem_pack") or ("oem_pack" in (m.get("sources") or [])):
                return True
            idx = self._ensure_index_loaded()
            for pid in (m.get("packages") or []):
                pmeta = idx.get("packages", {}).get(pid, {})
                if "oem_pack" in (pmeta.get("sources") or []):
                    return True
            return False

    def get_package_snapshot(self, pkg_id: str) -> Optional[Tuple[Dict[str, Any], str]]:
        clean_pid = os.path.basename(str(pkg_id or "").strip())
        if not clean_pid or clean_pid in (".", ".."):
            return None
        with self.lock:
            idx = self._ensure_index_loaded()
            pmeta = idx.get("packages", {}).get(clean_pid)
            if not pmeta:
                return None
            pdir = os.path.join(self.packages_dir, clean_pid)
            if not os.path.isdir(pdir) or os.path.islink(pdir):
                return None
            return (dict(pmeta), pdir)

    def resolve_device_hwids(self, hwids: Sequence[str], model: str = "") -> Dict[str, Any]:
        """
        Vraća lokalno pokrivene HWID-ove iz Pool-a (IMP-134/135/136):
        - Blokira firmware pakete iz svih izvora.
        - Dopušta isključivo `dch_role == "base"` pakete.
        - `SUBSYS_` specifičan pogodak uvek ima prednost nad generičkim bez `SUBSYS_`.
        - Manifest modela ima apsolutni prioritet nad globalnim `hwid_winners`.
        - Globalni fallback strogo odbija pakete drugog OEM brenda.
        """
        clean_hwids = [str(h).strip() for h in (hwids or []) if str(h).strip()]
        matches: List[Dict[str, Any]] = []
        unmatched: List[str] = []
        with self.lock:
            idx = self._ensure_index_loaded()
            pkgs_map = idx.get("packages", {})
            manifest = self._find_manifest_for_model(model) if model else None
            manifest_hmap = (manifest or {}).get("hwid_map") or {}
            model_brand = _detect_model_oem_brand(model, str((manifest or {}).get("manufacturer") or ""))

            def _is_valid_base(pid_try: Optional[str]) -> bool:
                if not pid_try or pid_try not in pkgs_map:
                    return False
                pmeta = pkgs_map[pid_try]
                pdir = os.path.join(self.packages_dir, pid_try)
                if os.path.islink(pdir) or not os.path.isdir(pdir):
                    return False
                if is_blocked_firmware_package(pmeta, pdir):
                    return False
                if _get_pkg_dch_role(pmeta) != "base":
                    return False
                if model_brand and not _is_pkg_compatible_with_oem_brand(pmeta, model_brand):
                    return False
                return True

            for raw_h in clean_hwids:
                cands = generate_hwid_candidates(raw_h)
                subsys_cands = [c for c in cands if _STRICT_SUBSYS_RE.search(c)]
                other_cands = [c for c in cands if not _STRICT_SUBSYS_RE.search(c)]
                chosen = None
                matched_cand = None

                # Dvostepena pretraga: prvo SUBSYS_ specifični, zatim ostali; u svakom nivou manifest > global
                for tier_cands in (subsys_cands, other_cands):
                    if not tier_cands:
                        continue
                    # 1. Apsolutni prioritet manifesta modela
                    for cand in tier_cands:
                        m_pid = manifest_hmap.get(cand.lower())
                        if _is_valid_base(m_pid):
                            chosen = m_pid
                            matched_cand = cand
                            break
                    if chosen:
                        break
                    # 2. Globalni fallback (samo ako manifest nema validan Base paket; uz strogu OEM izolaciju)
                    for cand in tier_cands:
                        g_pid = idx["hwid_winners"].get(cand.lower())
                        if _is_valid_base(g_pid):
                            chosen = g_pid
                            matched_cand = cand
                            break
                    if chosen:
                        break

                if chosen:
                    pmeta = pkgs_map.get(chosen, {})
                    matches.append({
                        "hwid": raw_h,
                        "matched_hwid": matched_cand or raw_h,
                        "pkg_id": chosen,
                        "inf_name": pmeta.get("inf_name"),
                        "driver_ver": pmeta.get("driver_ver"),
                        "driver_date": pmeta.get("driver_date"),
                        "sources": list(pmeta.get("sources") or []),
                        "has_cat": bool(pmeta.get("has_cat", True)),
                        "size_bytes": int(pmeta.get("size_bytes") or 0),
                    })
                else:
                    unmatched.append(raw_h)
        return {
            "matches": matches,
            "unmatched": unmatched,
            "has_oem_pack": bool(self.has_oem_pack_in_manifest(model)) if model else False,
        }

    def _deduplicate_selected_pids_locked(
        self,
        selected_pids: Sequence[str],
        idx: Dict[str, Any],
    ) -> List[str]:
        """
        Deduplikuje odabrane pakete za bundle po `pkg_id` i po `(inf_name.lower(), dch_role)`
        kada postoje istorijske duple verzije istog INF-a koje dele HWID ili `(provider, driver_class)`
        ili identičan `inf_sha256` (IMP-97).
        """
        pkgs = idx.get("packages", {})
        unique_order: List[str] = []
        seen = set()
        for pid in selected_pids:
            if pid and pid not in seen and pid in pkgs:
                seen.add(pid)
                unique_order.append(pid)

        # 1. Deduplikacija po identičnom (inf_name.lower(), inf_sha256)
        by_inf_sha: Dict[Tuple[str, str], str] = {}
        dropped = set()
        for pid in unique_order:
            pm = pkgs[pid]
            inf_n = os.path.basename(str(pm.get("inf_name") or "").strip()).lower()
            inf_s = str(pm.get("inf_sha256") or "").strip().lower()
            if inf_n and inf_s:
                key = (inf_n, inf_s)
                prev = by_inf_sha.get(key)
                if prev is None:
                    by_inf_sha[key] = pid
                else:
                    if self._is_package_better(pm, pkgs[prev]):
                        dropped.add(prev)
                        by_inf_sha[key] = pid
                    else:
                        dropped.add(pid)

        stage1 = [pid for pid in unique_order if pid not in dropped]

        # 2. Deduplikacija različitih verzija istog (inf_name.lower(), dch_role) koje dele HWID ili (provider, driver_class)
        by_inf_role: Dict[Tuple[str, str], List[str]] = {}
        for pid in stage1:
            pm = pkgs[pid]
            inf_n = os.path.basename(str(pm.get("inf_name") or "").strip()).lower()
            role = _get_pkg_dch_role(pm)
            if inf_n:
                by_inf_role.setdefault((inf_n, role), []).append(pid)

        for _, pids in by_inf_role.items():
            if len(pids) <= 1:
                continue
            best_pid = pids[0]
            for cand_pid in pids[1:]:
                if self._is_package_better(pkgs[cand_pid], pkgs[best_pid]):
                    best_pid = cand_pid
            best_meta = pkgs[best_pid]
            best_hws = {str(h).lower() for h in (best_meta.get("hwids") or [])}
            best_pc = (
                str(best_meta.get("provider") or "").strip().lower(),
                str(best_meta.get("driver_class") or "").strip().lower(),
            )
            for other_pid in pids:
                if other_pid == best_pid:
                    continue
                om = pkgs[other_pid]
                other_hws = {str(h).lower() for h in (om.get("hwids") or [])}
                other_pc = (
                    str(om.get("provider") or "").strip().lower(),
                    str(om.get("driver_class") or "").strip().lower(),
                )
                if (best_hws & other_hws) or (best_pc[0] and best_pc == other_pc):
                    dropped.add(other_pid)

        return [pid for pid in stage1 if pid not in dropped]

    def build_bundle_tar(
        self,
        model: str = "",
        missing_hwids: Optional[Sequence[str]] = None,
        all_hwids: Optional[Sequence[str]] = None,
        allow_stream_plan: bool = False,
        os_build: str = "",
    ) -> Dict[str, Any]:
        """
        Dinamički sastavlja (ili vraća iz bundles/ keša) minimalni, 100% deduplikovani `.tar` paket
        za traženi model i/ili konkretne HWID-ove uređaja:
        - IMP-97: filtrira manifest po `all_hwids` / `hwid_winners` (1 aktuelni winner po HWID-u)
          sa deduplikacijom fajlova i INF-ova.
        - IMP-113: blokira `Class=Firmware` i firmware/CFU pakete iz harvest izvora,
          uparuje DCH `Extension`/`SoftwareComponent` INF-ove u `clean_missing` (i `clean_all`) modu
          bez ubacivanja nesrodnih paketa modela, i čuva OS-build izolaciju (`26200` vs `26100`).
        """
        clean_missing = [str(h).strip() for h in (missing_hwids or []) if str(h).strip()]
        clean_all = [str(h).strip() for h in (all_hwids or []) if str(h).strip()]
        req_build = _normalize_os_build(os_build)

        selected_pids: List[str] = []
        seen_pids = set()
        matched_hwids: List[str] = []
        unmatched_hwids: List[str] = []
        pkg_snapshots: Dict[str, Tuple[Dict[str, Any], str]] = {}
        manifest_model: Optional[str] = None
        model_hits = 1

        with self.lock:
            idx = self._ensure_index_loaded()
            pkgs_map = idx.get("packages", {})
            manifest = self._find_manifest_for_model(model)
            manifest_model = (manifest or {}).get("model")
            model_brand = _detect_model_oem_brand(
                model or str(manifest_model or ""),
                str((manifest or {}).get("manufacturer") or ""),
            )
            manifest_hmap = (manifest or {}).get("hwid_map") or {}
            manifest_hmap_build = ((manifest or {}).get("hwid_map_by_build") or {}).get(req_build, {}) if req_build else {}
            global_winners_build = (idx.get("hwid_winners_by_build") or {}).get(req_build, {}) if req_build else {}
            manifest_dch_map = (manifest or {}).get("dch_hwid_map") or {}
            manifest_comp_map = (manifest or {}).get("component_map") or {}
            manifest_pkgs_list = list((manifest or {}).get("packages") or [])
            manifest_has_packages = bool(manifest and manifest_pkgs_list)

            def _is_valid_bundle_pkg(
                pid: Optional[str],
                enforce_build: bool = True,
                require_base: bool = False,
                enforce_oem: bool = True,
            ) -> bool:
                if not pid or pid not in pkgs_map:
                    return False
                pmeta = pkgs_map[pid]
                pdir = os.path.join(self.packages_dir, pid)
                if os.path.islink(pdir) or not os.path.isdir(pdir):
                    return False
                if is_blocked_firmware_package(pmeta, pdir):
                    return False
                if enforce_build and req_build and not _is_pkg_compatible_with_os_build(pmeta, req_build):
                    return False
                if enforce_oem and model_brand and not _is_pkg_compatible_with_oem_brand(pmeta, model_brand):
                    return False
                if require_base and _get_pkg_dch_role(pmeta) != "base":
                    return False
                return True

            def _add_pid(pid: Optional[str]) -> None:
                if pid and pid not in seen_pids and _is_valid_bundle_pkg(pid):
                    seen_pids.add(pid)
                    selected_pids.append(pid)

            def _pick_best_valid(candidates_pids: Iterable[Optional[str]], require_base: bool = False) -> Optional[str]:
                best_pid: Optional[str] = None
                for pid_try in candidates_pids:
                    if not _is_valid_bundle_pkg(pid_try, require_base=require_base):
                        continue
                    if best_pid is None or (
                        pid_try != best_pid and self._is_package_better(pkgs_map[pid_try], pkgs_map[best_pid])
                    ):
                        best_pid = pid_try
                return best_pid

            def _pick_from_manifest_for_cand(cand_l: str) -> Optional[str]:
                if req_build:
                    b_pid = manifest_hmap_build.get(cand_l)
                    if _is_valid_bundle_pkg(b_pid, require_base=True):
                        return b_pid
                m_pid = manifest_hmap.get(cand_l)
                if _is_valid_bundle_pkg(m_pid, require_base=True):
                    return m_pid
                return None

            def _pick_from_global_for_cand(cand_l: str) -> Optional[str]:
                if req_build:
                    gb_pid = global_winners_build.get(cand_l)
                    if _is_valid_bundle_pkg(gb_pid, require_base=True):
                        return gb_pid
                g_pid = idx["hwid_winners"].get(cand_l)
                if _is_valid_bundle_pkg(g_pid, require_base=True):
                    return g_pid
                return None

            def _pick_for_hwid(raw_h: str, allow_global_generic: bool = True) -> Optional[str]:
                """
                IMP-135/136:
                1. Isključivo `dch_role == "base"` paketi (Extension/SoftwareComponent idu preko `_collect_dch_companions`).
                2. `SUBSYS_` specifičan pogodak uvek ima prednost nad generičkim bez `SUBSYS_`.
                3. Manifest modela ima apsolutni prioritet — globalni `hwid_winners` ga ne sme pregaziti!
                4. Globalni fallback strogo poštuje OEM izolaciju (`model_brand`).
                """
                cands = generate_hwid_candidates(raw_h)
                subsys_cands = [c for c in cands if _STRICT_SUBSYS_RE.search(c)]
                other_cands = [c for c in cands if not _STRICT_SUBSYS_RE.search(c)]

                # Nivo 1: specifični VEN+DEV+SUBSYS kandidati (manifest > global)
                for cand in subsys_cands:
                    m_hit = _pick_from_manifest_for_cand(cand.lower())
                    if m_hit:
                        return m_hit
                for cand in subsys_cands:
                    g_hit = _pick_from_global_for_cand(cand.lower())
                    if g_hit:
                        return g_hit

                # Nivo 2: ostali/generički kandidati (manifest > global ako je dozvoljen)
                for cand in other_cands:
                    m_hit = _pick_from_manifest_for_cand(cand.lower())
                    if m_hit:
                        return m_hit
                if allow_global_generic:
                    for cand in other_cands:
                        g_hit = _pick_from_global_for_cand(cand.lower())
                        if g_hit:
                            return g_hit
                return None

            def _collect_dch_companions(raw_h: str, base_pid: Optional[str], allow_global: bool = False) -> List[str]:
                """
                Uparuje povezane DCH Extension i SoftwareComponent pakete za isti HWID (i njihove ComponentIDs)
                primarno iz manifesta modela, bez ubacivanja nesrodnih ili cross-OEM paketa (IMP-113/136).
                """
                cands = generate_hwid_candidates(raw_h)
                cand_lowers = [c.lower() for c in cands]
                cand_set = set(cand_lowers)

                # 1. Extension (i direktno HWID-vezani SoftwareComponent) paketi za iste HWID kandidate
                ext_by_inf: Dict[str, str] = {}

                def _consider_companion(pid_c: Optional[str]) -> None:
                    if not _is_valid_bundle_pkg(pid_c, enforce_oem=True):
                        return
                    pm_c = pkgs_map[pid_c]
                    if _get_pkg_dch_role(pm_c) not in ("extension", "software_component"):
                        return
                    inf_k = os.path.basename(str(pm_c.get("inf_name") or "").strip()).lower() or pid_c
                    prev = ext_by_inf.get(inf_k)
                    if prev is None or (pid_c != prev and self._is_package_better(pm_c, pkgs_map[prev])):
                        ext_by_inf[inf_k] = pid_c

                for cand_l in cand_lowers:
                    m_bucket = manifest_dch_map.get(cand_l)
                    if isinstance(m_bucket, dict):
                        for ext_pid in m_bucket.values():
                            _consider_companion(ext_pid)
                    elif isinstance(m_bucket, list):
                        for ext_pid in m_bucket:
                            _consider_companion(ext_pid)

                # Fallback za postojeće manifeste koji još nemaju dch_hwid_map polje
                if manifest_pkgs_list:
                    for m_pid in manifest_pkgs_list:
                        if not _is_valid_bundle_pkg(m_pid, enforce_oem=True):
                            continue
                        pm = pkgs_map[m_pid]
                        role = _get_pkg_dch_role(pm)
                        if role not in ("extension", "software_component"):
                            continue
                        pm_hws = {str(h).lower() for h in (pm.get("hwids") or [])}
                        if pm_hws & cand_set:
                            _consider_companion(m_pid)

                # Globalni DCH fallback (kad manifest nema poklapanje ili je generička ploča u clean_missing modu)
                if allow_global and not manifest_has_packages:
                    glob_dch = idx.get("dch_extensions") or {}
                    for cand_l in cand_lowers:
                        g_bucket = glob_dch.get(cand_l)
                        if isinstance(g_bucket, dict):
                            for ext_pid in g_bucket.values():
                                _consider_companion(ext_pid)

                companions: List[str] = list(ext_by_inf.values())

                # 2. SoftwareComponent paketi vezani preko ComponentIDs (SWC\...) sa Base i Extension INF-ova
                needed_cids = set()
                seed_pids = ([base_pid] if base_pid else []) + companions
                for spid in seed_pids:
                    pm_s = pkgs_map.get(spid) or {}
                    for cid in (pm_s.get("component_ids") or []):
                        norm_cid = _normalize_component_id(cid)
                        if norm_cid:
                            needed_cids.add(norm_cid.lower())

                if needed_cids:
                    comp_by_inf: Dict[str, str] = {}

                    def _consider_comp(pid_sc: Optional[str]) -> None:
                        if not _is_valid_bundle_pkg(pid_sc, enforce_oem=True):
                            return
                        pm_sc = pkgs_map[pid_sc]
                        if _get_pkg_dch_role(pm_sc) != "software_component":
                            return
                        inf_k = os.path.basename(str(pm_sc.get("inf_name") or "").strip()).lower() or pid_sc
                        prev = comp_by_inf.get(inf_k)
                        if prev is None or (pid_sc != prev and self._is_package_better(pm_sc, pkgs_map[prev])):
                            comp_by_inf[inf_k] = pid_sc

                    for cid_l in needed_cids:
                        c_bucket = manifest_comp_map.get(cid_l)
                        if isinstance(c_bucket, dict):
                            for sc_pid in c_bucket.values():
                                _consider_comp(sc_pid)
                        elif isinstance(c_bucket, list):
                            for sc_pid in c_bucket:
                                _consider_comp(sc_pid)

                    # Fallback za stare manifeste bez component_map
                    if manifest_pkgs_list:
                        for m_pid in manifest_pkgs_list:
                            if not _is_valid_bundle_pkg(m_pid, enforce_oem=True):
                                continue
                            pm = pkgs_map[m_pid]
                            role = _get_pkg_dch_role(pm)
                            if role != "software_component":
                                continue
                            pm_cids = {
                                _normalize_component_id(c).lower()
                                for c in (list(pm.get("component_ids") or []) + [h for h in (pm.get("hwids") or []) if str(h).upper().startswith("SWC\\")])
                                if _normalize_component_id(c)
                            }
                            if pm_cids & needed_cids:
                                _consider_comp(m_pid)

                    if allow_global and not comp_by_inf:
                        glob_comps = idx.get("dch_components") or {}
                        for cid_l in needed_cids:
                            g_bucket = glob_comps.get(cid_l)
                            if isinstance(g_bucket, dict):
                                for sc_pid in g_bucket.values():
                                    _consider_comp(sc_pid)

                    companions.extend(comp_by_inf.values())

                return companions

            if clean_missing:
                # Ciljani mod (IMP-113): pogođeni Base INF + povezani DCH Extension/SoftwareComponent INF-ovi
                # za iste HWID-ove iz manifesta, strogo bez nesrodnih ili cross-OEM paketa.
                for raw_h in clean_missing:
                    pid = _pick_for_hwid(raw_h, allow_global_generic=True)
                    companions = _collect_dch_companions(raw_h, pid, allow_global=True)
                    if pid or companions:
                        matched_hwids.append(raw_h)
                        if pid:
                            _add_pid(pid)
                        for comp_pid in companions:
                            _add_pid(comp_pid)
                    else:
                        unmatched_hwids.append(raw_h)
            elif clean_all:
                # IMP-97 / IMP-136: Filtriraj manifest po all_hwids sa apsolutnim prioritetom manifesta
                # i strogom OEM izolacijom.
                for raw_h in clean_all:
                    pid = _pick_for_hwid(raw_h, allow_global_generic=not manifest_has_packages)
                    companions = _collect_dch_companions(raw_h, pid, allow_global=not manifest_has_packages)
                    if pid or companions:
                        matched_hwids.append(raw_h)
                        if pid:
                            _add_pid(pid)
                        for comp_pid in companions:
                            _add_pid(comp_pid)
                    else:
                        unmatched_hwids.append(raw_h)
            else:
                # Puni mod modela bez eksplicitne liste HWID-ova (IMP-97 / IMP-135 / IMP-136):
                # apsolutni prioritet manifesta modela; globalni hwid_winners samo kao fallback!
                if manifest:
                    active_hmap = dict(manifest_hmap)
                    if req_build and manifest_hmap_build:
                        active_hmap.update(manifest_hmap_build)
                    if active_hmap:
                        for hw_l, m_pid in active_hmap.items():
                            if not is_valid_pool_hwid(hw_l) or str(hw_l).lower().startswith("swc\\"):
                                continue
                            chosen = _pick_from_manifest_for_cand(hw_l)
                            if not chosen and _is_valid_bundle_pkg(m_pid, require_base=True):
                                chosen = m_pid
                            if not chosen:
                                chosen = _pick_from_global_for_cand(hw_l)
                            if chosen:
                                _add_pid(chosen)
                        for hw_l, bucket in manifest_dch_map.items():
                            if not is_valid_pool_hwid(hw_l):
                                continue
                            vals = bucket.values() if isinstance(bucket, dict) else (bucket if isinstance(bucket, list) else [])
                            for dch_pid in vals:
                                _add_pid(dch_pid)
                        for bucket in manifest_comp_map.values():
                            vals = bucket.values() if isinstance(bucket, dict) else (bucket if isinstance(bucket, list) else [])
                            for comp_pid in vals:
                                _add_pid(comp_pid)
                        # Sačuvaj i validne ne-blokirane pakete bez HWID-ova / stare DCH pakete iz manifest["packages"]
                        for pid in manifest_pkgs_list:
                            if not _is_valid_bundle_pkg(pid):
                                continue
                            pm = pkgs_map[pid]
                            role = _get_pkg_dch_role(pm)
                            if (not pm.get("hwids")) or role in ("extension", "software_component"):
                                _add_pid(pid)
                    else:
                        # Legacy manifest bez hwid_map: izaberi po 1 najbolji Base paket po HWID-u + validne DCH
                        legacy_winners: Dict[str, str] = {}
                        for pid in manifest_pkgs_list:
                            if not _is_valid_bundle_pkg(pid):
                                continue
                            pm = pkgs_map[pid]
                            role = _get_pkg_dch_role(pm)
                            if role in ("extension", "software_component"):
                                _add_pid(pid)
                                continue
                            p_hws = [h for h in (pm.get("hwids") or []) if is_valid_pool_hwid(h)]
                            if not p_hws:
                                _add_pid(pid)
                                continue
                            for hw in p_hws:
                                hw_l = hw.lower()
                                prev = legacy_winners.get(hw_l)
                                if prev is None or self._is_package_better(pm, pkgs_map[prev]):
                                    legacy_winners[hw_l] = pid
                        for pid in legacy_winners.values():
                            _add_pid(pid)

            selected_pids = self._deduplicate_selected_pids_locked(selected_pids, idx)

            for pid in selected_pids:
                pmeta = dict(pkgs_map.get(pid, {}))
                pkg_snapshots[pid] = (pmeta, os.path.join(self.packages_dir, pid))

            if selected_pids and allow_stream_plan:
                raw_hit_key = manifest_model or model
                if raw_hit_key and str(raw_hit_key).strip():
                    try:
                        hit_key = sanitize_model_pack_name(str(raw_hit_key)).lower()
                    except ValueError:
                        hit_key = f"__hash_{hashlib.sha256('|'.join(sorted(selected_pids)).encode('utf-8')).hexdigest()[:12]}"
                else:
                    hit_key = f"__hash_{hashlib.sha256('|'.join(sorted(selected_pids)).encode('utf-8')).hexdigest()[:12]}"
                hits_map = idx.setdefault("model_hits", {})
                model_hits = int(hits_map.get(hit_key, 0)) + 1
                hits_map[hit_key] = model_hits
                self._save_index_locked(idx)

        if not selected_pids:
            return {
                "available": False,
                "model": manifest_model or model,
                "package_count": 0,
                "matched_hwids": matched_hwids,
                "missing_unmatched_hwids": unmatched_hwids,
                "bundle_path": None,
                "bundle_filename": None,
                "size_bytes": 0,
                "size_mb": 0.0,
                "sha256": None,
                "sources": [],
                "packages": [],
            }

        sorted_pids = sorted(selected_pids)
        bundle_hash = hashlib.sha256("|".join(sorted_pids).encode("utf-8")).hexdigest()[:24]
        safe_model_lbl = "pool"
        if model and str(model).strip():
            try:
                safe_model_lbl = sanitize_model_pack_name(model)
            except ValueError:
                safe_model_lbl = "pool"
        bundle_filename = f"{safe_model_lbl}_{bundle_hash[:10]}.tar"
        bundle_path = os.path.join(self.bundles_dir, f"{bundle_hash}.tar")
        meta_path = os.path.join(self.bundles_dir, f"{bundle_hash}.json")

        bundle_sha = None
        cache_hit = False
        if (
            os.path.isfile(bundle_path)
            and not os.path.islink(bundle_path)
            and os.path.isfile(meta_path)
            and not os.path.islink(meta_path)
        ):
            try:
                with open(meta_path, "r", encoding="utf-8") as mf:
                    bmeta = json.load(mf)
                if bmeta.get("sha256") and os.path.getsize(bundle_path) > 0:
                    bundle_sha = bmeta["sha256"]
                    cache_hit = True
                    try:
                        os.utime(bundle_path, None)
                        os.utime(meta_path, None)
                    except OSError:
                        pass
            except Exception:
                bundle_sha = None
                cache_hit = False

        estimated_bytes = sum(int(pkg_snapshots.get(pid, ({}, ""))[0].get("size_bytes") or 0) for pid in sorted_pids)
        max_cache_bytes = int(self.bundle_cache_max_bytes)
        should_cache = (model_hits >= self.bundle_cache_min_hits) and (estimated_bytes <= max_cache_bytes)

        if not bundle_sha and allow_stream_plan and not should_cache:
            pkg_details = []
            pkg_entries = []
            sources_set = set()
            for pid in sorted_pids:
                pm, pdir = pkg_snapshots.get(pid, ({}, os.path.join(self.packages_dir, pid)))
                for s in (pm.get("sources") or []):
                    sources_set.add(s)
                pkg_details.append({
                    "pkg_id": pid,
                    "inf_name": pm.get("inf_name"),
                    "driver_ver": pm.get("driver_ver"),
                    "driver_date": pm.get("driver_date"),
                    "driver_class": pm.get("driver_class"),
                    "sources": pm.get("sources", []),
                    "size_bytes": pm.get("size_bytes", 0),
                })
                pkg_entries.append((pid, pm, pdir))
            return {
                "available": True,
                "cache_hit": False,
                "stream_only": True,
                "model_hits": model_hits,
                "estimated_bytes": estimated_bytes,
                "model": manifest_model or safe_model_lbl,
                "package_count": len(sorted_pids),
                "matched_hwids": matched_hwids,
                "missing_unmatched_hwids": unmatched_hwids,
                "bundle_path": None,
                "bundle_filename": bundle_filename,
                "size_bytes": estimated_bytes,
                "size_mb": round(estimated_bytes / (1024 * 1024), 2),
                "sha256": None,
                "sources": sorted(sources_set),
                "packages": pkg_details,
                "package_entries": pkg_entries,
            }

        if not bundle_sha:
            self.enforce_bundles_quota()
            os.makedirs(self.bundles_dir, exist_ok=True)
            tmp_tar = f"{bundle_path}.{uuid.uuid4().hex[:6]}.tmp"
            tmp_meta = f"{meta_path}.{uuid.uuid4().hex[:6]}.tmp"
            try:
                with open(tmp_tar, "wb") as raw_out:
                    hash_writer = _HashingFileWrapper(raw_out)
                    with tarfile.open(fileobj=hash_writer, mode="w") as tf:
                        seen_arcnames = set()
                        for pid in sorted_pids:
                            pmeta, pdir = pkg_snapshots.get(pid, ({}, os.path.join(self.packages_dir, pid)))
                            if not os.path.isdir(pdir) or os.path.islink(pdir):
                                continue
                            if is_blocked_firmware_package(pmeta, pdir):
                                continue
                            real_pdir = os.path.realpath(pdir)
                            stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(pmeta.get("inf_stem") or "drv")).strip("_") or "drv"
                            folder_prefix = f"{stem}_{pid[:8]}"
                            for rdir, dirnames, files in os.walk(real_pdir, followlinks=False):
                                dirnames[:] = [
                                    d for d in sorted(dirnames)
                                    if not os.path.islink(os.path.join(rdir, d))
                                ]
                                for fn in sorted(files):
                                    if fn.lower().endswith(FORBIDDEN_DRIVER_EXTENSIONS):
                                        continue
                                    full_f = os.path.join(rdir, fn)
                                    if os.path.islink(full_f):
                                        continue
                                    real_f = os.path.realpath(full_f)
                                    if os.path.commonpath([real_pdir, real_f]) != real_pdir:
                                        continue
                                    rel = os.path.relpath(real_f, real_pdir).replace("\\", "/")
                                    arcname = f"{folder_prefix}/{rel}"
                                    arc_low = arcname.lower()
                                    if arc_low in seen_arcnames:
                                        continue
                                    seen_arcnames.add(arc_low)
                                    tf.add(real_f, arcname=arcname, recursive=False)
                    hash_writer.flush()
                    bundle_sha = hash_writer.hexdigest()
                os.replace(tmp_tar, bundle_path)
                with open(tmp_meta, "w", encoding="utf-8") as mf:
                    json.dump({"sha256": bundle_sha, "packages": sorted_pids, "created_at": datetime.now().isoformat()}, mf)
                os.replace(tmp_meta, meta_path)
                self.enforce_bundles_quota()
            except Exception:
                for leftover in (tmp_tar, tmp_meta):
                    if os.path.exists(leftover) and not os.path.islink(leftover):
                        try:
                            os.remove(leftover)
                        except OSError:
                            pass
                raise

        sz_bytes = os.path.getsize(bundle_path)
        pkg_details = []
        sources_set = set()
        for pid in sorted_pids:
            pm, _ = pkg_snapshots.get(pid, ({}, ""))
            for s in (pm.get("sources") or []):
                sources_set.add(s)
            pkg_details.append({
                "pkg_id": pid,
                "inf_name": pm.get("inf_name"),
                "driver_ver": pm.get("driver_ver"),
                "driver_date": pm.get("driver_date"),
                "driver_class": pm.get("driver_class"),
                "sources": pm.get("sources", []),
                "size_bytes": pm.get("size_bytes", 0),
            })

        return {
            "available": True,
            "cache_hit": cache_hit,
            "model": manifest_model or safe_model_lbl,
            "package_count": len(sorted_pids),
            "matched_hwids": matched_hwids,
            "missing_unmatched_hwids": unmatched_hwids,
            "bundle_path": bundle_path,
            "bundle_filename": bundle_filename,
            "size_bytes": sz_bytes,
            "size_mb": round(sz_bytes / (1024 * 1024), 2),
            "sha256": bundle_sha,
            "sources": sorted(sources_set),
            "packages": pkg_details,
        }

    def migrate_legacy_stores(
        self,
        model_packs_dir: Optional[str] = None,
        drivers_cache_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Indeksira i deduplikuje postojeće `<Model>.tar` arhive i `drivers_cache/*.cab` fajlove
        u jedinstveni Driver Pool bez brisanja izvornih fajlova.
        """
        migrated_tars = 0
        migrated_cabs = 0
        errors: List[str] = []
        totals = {"packages_added": 0, "dedup_hits": 0, "dedup_saved_bytes": 0}

        if model_packs_dir and os.path.isdir(model_packs_dir):
            for fn in sorted(os.listdir(model_packs_dir)):
                if not fn.lower().endswith(".tar"):
                    continue
                fp = os.path.join(model_packs_dir, fn)
                if not os.path.isfile(fp) or os.path.getsize(fp) < 512:
                    continue
                model_stem = os.path.splitext(fn)[0]
                try:
                    res = self.ingest_archive(fp, source="harvest", model=model_stem)
                    migrated_tars += 1
                    totals["packages_added"] += int(res.get("packages_added") or 0)
                    totals["dedup_hits"] += int(res.get("dedup_hits") or 0)
                    totals["dedup_saved_bytes"] += int(res.get("dedup_saved_bytes") or 0)
                except Exception as ex:
                    errors.append(f"{fn}: {ex}")

        if drivers_cache_dir and os.path.isdir(drivers_cache_dir):
            seen_cab_sha = set()
            for fn in sorted(os.listdir(drivers_cache_dir)):
                if not fn.lower().endswith(".cab"):
                    continue
                fp = os.path.join(drivers_cache_dir, fn)
                if not os.path.isfile(fp) or os.path.getsize(fp) <= 0:
                    continue
                try:
                    fsha = _file_sha256(fp)
                    if fsha in seen_cab_sha:
                        continue
                    seen_cab_sha.add(fsha)
                    res = self.ingest_archive(fp, source="ms_catalog")
                    migrated_cabs += 1
                    totals["packages_added"] += int(res.get("packages_added") or 0)
                    totals["dedup_hits"] += int(res.get("dedup_hits") or 0)
                    totals["dedup_saved_bytes"] += int(res.get("dedup_saved_bytes") or 0)
                except Exception as ex:
                    errors.append(f"{fn}: {ex}")

        return {
            "status": "ok",
            "migrated_tars": migrated_tars,
            "migrated_cabs": migrated_cabs,
            **totals,
            "errors": errors[:25],
        }

    def enforce_bundles_quota(
        self,
        max_bundles_gb: Optional[float] = None,
        bundle_ttl_hours: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Primenjuje LRU + TTL evikciju nad `bundles_dir` (IMP-63):
        - Nikada ne prati symlinkove niti izlazi van `bundles_dir` (`commonpath`).
        - Nikada ne briše aktivne `.tmp` fajlove.
        """
        max_gb = float(max_bundles_gb) if max_bundles_gb is not None else self.max_bundles_gb
        ttl_h = float(bundle_ttl_hours) if bundle_ttl_hours is not None else self.bundle_ttl_hours
        max_bytes = int(max_gb * (1024 ** 3)) if max_gb > 0 else None
        ttl_sec = float(ttl_h * 3600.0) if ttl_h > 0 else None
        try:
            from servishub.config import enforce_directory_lru_quota
            return enforce_directory_lru_quota(
                self.bundles_dir,
                max_bytes=max_bytes,
                ttl_seconds=ttl_sec,
                paired_extensions={".tar": (".json",)},
                recursive=False,
            )
        except Exception:
            return {"removed_files": 0, "freed_bytes": 0, "remaining_bytes": 0}

    def delta_check(
        self,
        model: str,
        packages: Optional[List[Dict[str, Any]]],
        os_build: str = "",
    ) -> Dict[str, Any]:
        """
        Brza provera koji su klijentski INF paketi već prisutni u Driver Pool-u (sa jednakom
        ili novijom verzijom i kompatibilnim `os_build`), a koji nedostaju i zahtevaju delta
        harvest upload (2A). Blokirani firmware/CFU INF paketi se nikada ne traže za harvest (IMP-113).
        """
        pkg_list = packages if isinstance(packages, list) else []
        req_build = _normalize_os_build(os_build)
        clean_model = ""
        if model and str(model).strip():
            try:
                clean_model = sanitize_model_pack_name(model)
            except ValueError:
                clean_model = str(model).strip()

        already_in_pool = 0
        missing_infs: List[str] = []
        blocked_infs: List[str] = []

        with self.lock:
            idx = self._ensure_index_loaded()
            pkgs_map = idx.get("packages", {})
            hwid_winners = idx.get("hwid_winners", {})
            hwid_winners_build = (idx.get("hwid_winners_by_build") or {}).get(req_build, {}) if req_build else {}
            dch_extensions = idx.get("dch_extensions") or {}
            manifest = self._find_manifest_for_model(model)
            manifest_model = (manifest or {}).get("model")
            model_brand = _detect_model_oem_brand(
                model or str(manifest_model or ""),
                str((manifest or {}).get("manufacturer") or ""),
            )
            manifest_hmap = (manifest or {}).get("hwid_map") or {}
            manifest_hmap_build = ((manifest or {}).get("hwid_map_by_build") or {}).get(req_build, {}) if req_build else {}
            manifest_dch_map = (manifest or {}).get("dch_hwid_map") or {}
            manifest_comp_map = (manifest or {}).get("component_map") or {}
            dch_components = idx.get("dch_components") or {}

            for item in pkg_list:
                if not isinstance(item, dict):
                    continue
                inf_name = str(item.get("inf_name") or item.get("inf") or "").strip()
                if not inf_name:
                    continue
                drv_class = str(item.get("driver_class") or item.get("class") or "").strip()
                drv_guid = str(item.get("class_guid") or "").strip()
                raw_cats = item.get("catalog_files") or item.get("catalog_file") or []
                if isinstance(raw_cats, str):
                    raw_cats = [raw_cats]
                raw_hwids = item.get("hwids") or []
                if isinstance(raw_hwids, str):
                    raw_hwids = [raw_hwids]
                if is_blocked_firmware_inf(
                    inf_name, drv_class, class_guid=drv_guid, catalog_files=raw_cats, hwids=raw_hwids
                ):
                    blocked_infs.append(inf_name)
                    continue

                cand_ver = str(item.get("driver_ver") or item.get("version") or "").strip()
                cand_date = str(item.get("driver_date") or "").strip()
                cand_sha = str(item.get("sha256") or "").strip().lower()
                role_c = _get_dch_role(drv_class, class_guid=drv_guid)
                inf_k_c = os.path.basename(inf_name).lower()

                in_pool = False
                # 1. Direktno poklapanje po SHA-256 (pkg_id ili inf_sha256)
                if cand_sha:
                    if cand_sha in pkgs_map and os.path.isdir(os.path.join(self.packages_dir, cand_sha)):
                        in_pool = True
                    else:
                        for pid, pmeta in pkgs_map.items():
                            if str(pmeta.get("inf_sha256") or "").lower() == cand_sha and os.path.isdir(os.path.join(self.packages_dir, pid)):
                                in_pool = True
                                break

                # 2. Provera po HWID + verziji + OS buildu u manifestu modela i globalnim hwid_winners
                if not in_pool and raw_hwids:
                    cand_meta = {
                        "driver_ver": cand_ver,
                        "driver_date": cand_date,
                        "source": "harvest",
                        "os_build": req_build,
                        "os_builds": [req_build] if req_build else [],
                    }
                    all_hwids_covered = True
                    any_matched = False
                    for raw_h in raw_hwids:
                        h_str = str(raw_h or "").strip()
                        if not h_str:
                            continue
                        matched_pid = None
                        for cand_h in generate_hwid_candidates(h_str):
                            cl = cand_h.lower()
                            if role_c == "extension":
                                cand_pool = [
                                    (manifest_dch_map.get(cl) or {}).get(inf_k_c) if isinstance(manifest_dch_map.get(cl), dict) else None,
                                    (dch_extensions.get(cl) or {}).get(inf_k_c) if isinstance(dch_extensions.get(cl), dict) else None,
                                ]
                            elif role_c == "software_component":
                                cand_pool = [
                                    (manifest_comp_map.get(cl) or {}).get(inf_k_c) if isinstance(manifest_comp_map.get(cl), dict) else None,
                                    (dch_components.get(cl) or {}).get(inf_k_c) if isinstance(dch_components.get(cl), dict) else None,
                                ]
                            else:
                                cand_pool = [
                                    manifest_hmap_build.get(cl) if req_build else None,
                                    manifest_hmap.get(cl),
                                    hwid_winners_build.get(cl) if req_build else None,
                                    hwid_winners.get(cl),
                                ]
                            for try_pid in cand_pool:
                                if not try_pid or try_pid not in pkgs_map:
                                    continue
                                pdir = os.path.join(self.packages_dir, try_pid)
                                if os.path.islink(pdir) or not os.path.isdir(pdir):
                                    continue
                                pmeta = pkgs_map[try_pid]
                                if is_blocked_firmware_package(pmeta, pdir):
                                    continue
                                if role_c == "base" and _get_pkg_dch_role(pmeta) != "base":
                                    continue
                                if model_brand and not _is_pkg_compatible_with_oem_brand(pmeta, model_brand):
                                    continue
                                if req_build and not _is_pkg_compatible_with_os_build(pmeta, req_build):
                                    continue
                                matched_pid = try_pid
                                break
                            if matched_pid:
                                break
                        if not matched_pid:
                            all_hwids_covered = False
                            break
                        any_matched = True
                        existing_meta = pkgs_map.get(matched_pid, {})
                        if self._is_package_better(cand_meta, existing_meta):
                            all_hwids_covered = False
                            break
                    if any_matched and all_hwids_covered:
                        in_pool = True

                if in_pool:
                    already_in_pool += 1
                else:
                    missing_infs.append(inf_name)

        return {
            "status": "ok",
            "model": manifest_model or clean_model or model,
            "os_build": req_build or str(os_build or "").strip(),
            "total_checked": len(pkg_list),
            "already_in_pool": already_in_pool,
            "missing_infs": missing_infs,
            "blocked_infs": blocked_infs,
            "harvest_needed": len(missing_infs) > 0,
        }

    def _compact_manifests_locked(self, idx: Dict[str, Any]) -> Dict[str, Any]:
        """
        Interna korenska sanacija i sažimanje `pool_index.json` i svih `manifests/*.json`
        (IMP-97 / IMP-113 / IMP-134 / IMP-135 / IMP-136):
        - Uklanja firmware/CFU pakete iz SVIH izvora (`harvest`, `oem_pack`, `ms_catalog`).
        - Uklanja lažne NDI `*...` HWID ključeve (`*physical`, `*tcpcheck`, itd.) iz paketa,
          indeksa i manifesta.
        - Izbacuje `Extension`/`SoftwareComponent` iz `hwid_winners`, `hwid_winners_by_build`,
          `manifest["hwid_map"]` i `manifest["hwid_map_by_build"]`, i prebacuje ih u
          `dch_extensions`/`dch_components` (i `dch_hwid_map`/`component_map`).
        - Uklanja cross-OEM pakete iz manifesta modela i čuva apsolutni prioritet manifesta.
        Mora se pozivati pod `self.lock`.
        """
        pkgs = idx.get("packages", {})
        valid_pkg_cache: Dict[str, bool] = {}
        fw_pkg_cache: Dict[str, bool] = {}

        def _is_fw_pkg(pid: Optional[str]) -> bool:
            if not pid or pid not in pkgs:
                return False
            cached = fw_pkg_cache.get(pid)
            if cached is not None:
                return cached
            pdir = os.path.join(self.packages_dir, pid)
            res_fw = is_blocked_firmware_package(pkgs[pid], pdir)
            fw_pkg_cache[pid] = res_fw
            return res_fw

        def _valid_pkg(pid: Optional[str]) -> bool:
            if not pid:
                return False
            cached = valid_pkg_cache.get(pid)
            if cached is not None:
                return cached
            if pid not in pkgs:
                valid_pkg_cache[pid] = False
                return False
            pdir = os.path.join(self.packages_dir, pid)
            if os.path.islink(pdir) or not os.path.isdir(pdir):
                valid_pkg_cache[pid] = False
                return False
            if _is_fw_pkg(pid):
                valid_pkg_cache[pid] = False
                return False
            valid_pkg_cache[pid] = True
            return True

        idx_changed = False
        fake_hwids_removed = 0
        dch_misplaced_fixed = 0
        cross_oem_removed = 0
        fw_removed_ids = set()

        # 0. Očisti nevalidne HWID-ove i normalizuj dch_role unutar idx["packages"]
        for pid, pmeta in pkgs.items():
            if not isinstance(pmeta, dict):
                continue
            if _is_fw_pkg(pid):
                fw_removed_ids.add(pid)
                continue
            if not _valid_pkg(pid):
                continue
            old_hws = list(pmeta.get("hwids") or [])
            clean_hws = [h for h in old_hws if is_valid_pool_hwid(h)]
            if len(clean_hws) != len(old_hws):
                fake_hwids_removed += (len(old_hws) - len(clean_hws))
                pmeta["hwids"] = clean_hws
                idx_changed = True
            canon_role = _get_pkg_dch_role(pmeta)
            if pmeta.get("dch_role") != canon_role:
                pmeta["dch_role"] = canon_role
                idx_changed = True

        # Helper za prebacivanje pogrešno smeštenog Extension/SoftwareComponent paketa u globalne DCH mape
        dch_extensions = idx.setdefault("dch_extensions", {})
        dch_components = idx.setdefault("dch_components", {})
        relocated_dch_pids = set()

        def _relocate_global_dch(pid: str, hw_hint: str = "") -> None:
            pmeta = pkgs.get(pid)
            if not pmeta or not _valid_pkg(pid):
                return
            role = _get_pkg_dch_role(pmeta)
            inf_k = os.path.basename(str(pmeta.get("inf_name") or "").strip()).lower() or pid
            already_relocated = pid in relocated_dch_pids
            if role == "extension":
                if already_relocated:
                    hw_targets = (
                        [hw_hint.lower()]
                        if hw_hint and is_valid_pool_hwid(hw_hint) and not hw_hint.lower().startswith("swc\\")
                        else []
                    )
                else:
                    relocated_dch_pids.add(pid)
                    hw_seen = {
                        h.lower()
                        for h in (pmeta.get("hwids") or [])
                        if is_valid_pool_hwid(h) and not str(h).upper().startswith("SWC\\")
                    }
                    if hw_hint and is_valid_pool_hwid(hw_hint) and not hw_hint.lower().startswith("swc\\"):
                        hw_seen.add(hw_hint.lower())
                    hw_targets = list(hw_seen)
                for hw_l in hw_targets:
                    bucket = dch_extensions.setdefault(hw_l, {})
                    cur = bucket.get(inf_k)
                    if not cur or not _valid_pkg(cur) or (cur != pid and self._is_package_better(pmeta, pkgs[cur])):
                        bucket[inf_k] = pid
            elif role == "software_component":
                if already_relocated:
                    return
                relocated_dch_pids.add(pid)
                for cid in (pmeta.get("component_ids") or []):
                    cid_l = _normalize_component_id(cid).lower()
                    if cid_l:
                        bucket = dch_components.setdefault(cid_l, {})
                        cur = bucket.get(inf_k)
                        if not cur or not _valid_pkg(cur) or (cur != pid and self._is_package_better(pmeta, pkgs[cur])):
                            bucket[inf_k] = pid
                for hw in (pmeta.get("hwids") or []):
                    if str(hw).upper().startswith("SWC\\"):
                        cid_l = _normalize_component_id(hw).lower()
                        if cid_l:
                            bucket = dch_components.setdefault(cid_l, {})
                            cur = bucket.get(inf_k)
                            if not cur or not _valid_pkg(cur) or (cur != pid and self._is_package_better(pmeta, pkgs[cur])):
                                bucket[inf_k] = pid
                    elif is_valid_pool_hwid(hw):
                        bucket = dch_extensions.setdefault(hw.lower(), {})
                        cur = bucket.get(inf_k)
                        if not cur or not _valid_pkg(cur) or (cur != pid and self._is_package_better(pmeta, pkgs[cur])):
                            bucket[inf_k] = pid

        # 1. Saniraj globalne mape pobednika (izbaci nepostojeće, firmware iz svih izvora, lažne HWID-ove i non-base)
        hwid_winners = idx.setdefault("hwid_winners", {})
        needs_base_replacement = set()
        for hw, pid in list(hwid_winners.items()):
            hw_l = str(hw).lower()
            if not is_valid_pool_hwid(hw_l) or hw_l.startswith("swc\\"):
                hwid_winners.pop(hw, None)
                fake_hwids_removed += 1
                idx_changed = True
                continue
            if not _valid_pkg(pid):
                hwid_winners.pop(hw, None)
                needs_base_replacement.add(hw_l)
                idx_changed = True
                continue
            if _get_pkg_dch_role(pkgs[pid]) != "base":
                hwid_winners.pop(hw, None)
                _relocate_global_dch(pid, hw_hint=hw_l)
                needs_base_replacement.add(hw_l)
                dch_misplaced_fixed += 1
                idx_changed = True

        if needs_base_replacement:
            for pid, pmeta in pkgs.items():
                if not _valid_pkg(pid):
                    continue
                if _get_pkg_dch_role(pmeta) != "base":
                    continue
                for hw in (pmeta.get("hwids") or []):
                    hw_l = str(hw).lower()
                    if hw_l in needs_base_replacement and is_valid_pool_hwid(hw_l) and not hw_l.startswith("swc\\"):
                        cur = hwid_winners.get(hw_l)
                        if cur is None or self._is_package_better(pmeta, pkgs[cur]):
                            hwid_winners[hw_l] = pid

        hwid_winners_by_build = idx.setdefault("hwid_winners_by_build", {})
        for bk in list(hwid_winners_by_build.keys()):
            bmap = hwid_winners_by_build.get(bk)
            if not isinstance(bmap, dict):
                hwid_winners_by_build.pop(bk, None)
                idx_changed = True
                continue
            b_needs_replace = set()
            for hw_l in list(bmap.keys()):
                pid_b = bmap[hw_l]
                if not is_valid_pool_hwid(hw_l) or str(hw_l).lower().startswith("swc\\"):
                    bmap.pop(hw_l, None)
                    fake_hwids_removed += 1
                    idx_changed = True
                elif not _valid_pkg(pid_b):
                    bmap.pop(hw_l, None)
                    b_needs_replace.add(str(hw_l).lower())
                    idx_changed = True
                elif _get_pkg_dch_role(pkgs[pid_b]) != "base":
                    bmap.pop(hw_l, None)
                    _relocate_global_dch(pid_b, hw_hint=str(hw_l).lower())
                    b_needs_replace.add(str(hw_l).lower())
                    dch_misplaced_fixed += 1
                    idx_changed = True
            if b_needs_replace:
                for pid, pmeta in pkgs.items():
                    if not _valid_pkg(pid) or _get_pkg_dch_role(pmeta) != "base":
                        continue
                    if not _is_pkg_compatible_with_os_build(pmeta, bk):
                        continue
                    for hw in (pmeta.get("hwids") or []):
                        hw_l = str(hw).lower()
                        if hw_l in b_needs_replace:
                            cur = bmap.get(hw_l)
                            if cur is None or self._is_package_better(pmeta, pkgs[cur]):
                                bmap[hw_l] = pid
            if not bmap:
                hwid_winners_by_build.pop(bk, None)
                idx_changed = True

        for dch_key in ("dch_extensions", "dch_components"):
            dmap = idx.setdefault(dch_key, {})
            for k in list(dmap.keys()):
                if dch_key == "dch_extensions" and not is_valid_pool_hwid(k):
                    dmap.pop(k, None)
                    fake_hwids_removed += 1
                    idx_changed = True
                    continue
                bucket = dmap.get(k)
                if not isinstance(bucket, dict):
                    dmap.pop(k, None)
                    idx_changed = True
                    continue
                for inf_k in list(bucket.keys()):
                    if not _valid_pkg(bucket[inf_k]):
                        bucket.pop(inf_k, None)
                        idx_changed = True
                if not bucket:
                    dmap.pop(k, None)
                    idx_changed = True

        # 2. Saniraj i sažmi sve manifests/*.json
        manifests_scanned = 0
        manifests_compacted = 0
        packages_removed = 0
        firmware_removed = len(fw_removed_ids)
        bytes_reclaimed = 0
        details: List[Dict[str, Any]] = []

        if not os.path.isdir(self.manifests_dir) or os.path.islink(self.manifests_dir):
            return {
                "status": "ok",
                "idx_changed": idx_changed,
                "manifests_scanned": 0,
                "manifests_compacted": 0,
                "packages_removed_from_manifests": 0,
                "firmware_removed": firmware_removed,
                "fake_hwids_removed": fake_hwids_removed,
                "dch_misplaced_fixed": dch_misplaced_fixed,
                "cross_oem_removed": cross_oem_removed,
                "bytes_reclaimed_in_manifests": 0,
                "details": [],
            }

        real_mdir = os.path.realpath(self.manifests_dir)
        for fn in sorted(os.listdir(real_mdir)):
            if not fn.endswith(".json") or fn.startswith(".") or ".." in fn:
                continue
            fp = os.path.join(real_mdir, fn)
            if os.path.islink(fp) or not os.path.isfile(fp):
                continue
            try:
                if os.path.commonpath([real_mdir, os.path.realpath(fp)]) != real_mdir:
                    continue
                with open(fp, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
            except Exception:
                continue
            if not isinstance(manifest, dict):
                continue

            manifests_scanned += 1
            model_brand = _detect_model_oem_brand(
                str(manifest.get("model") or manifest.get("raw_model") or os.path.splitext(fn)[0]),
                str(manifest.get("manufacturer") or ""),
            )
            old_pkgs = list(manifest.get("packages") or [])
            old_total_bytes = int(manifest.get("total_bytes") or 0)
            old_hwid_map = dict(manifest.get("hwid_map") or {})
            old_hwid_map_by_build = {
                str(bk): dict(bv)
                for bk, bv in (manifest.get("hwid_map_by_build") or {}).items()
                if isinstance(bv, dict)
            }
            old_dch_map = {
                str(hk): (dict(hv) if isinstance(hv, dict) else {})
                for hk, hv in (manifest.get("dch_hwid_map") or {}).items()
            }
            old_comp_map = {
                str(ck): (dict(cv) if isinstance(cv, dict) else {})
                for ck, cv in (manifest.get("component_map") or {}).items()
            }

            all_old_pids = set(old_pkgs) | set(old_hwid_map.values())
            for bmap in old_hwid_map_by_build.values():
                all_old_pids.update(bmap.values())
            for bucket in old_dch_map.values():
                all_old_pids.update(bucket.values())
            for bucket in old_comp_map.values():
                all_old_pids.update(bucket.values())

            m_fw_removed = sum(1 for pid in all_old_pids if _is_fw_pkg(pid))
            m_cross_oem_pids = {
                pid for pid in all_old_pids
                if _valid_pkg(pid) and model_brand and not _is_pkg_compatible_with_oem_brand(pkgs[pid], model_brand)
            }
            m_cross_oem_removed = len(m_cross_oem_pids)
            m_fake_hwids = 0
            m_dch_fixed = 0

            valid_manifest_pid_cache: Dict[str, bool] = {}

            def _valid_for_manifest(pid: Optional[str]) -> bool:
                if not pid:
                    return False
                cached_m = valid_manifest_pid_cache.get(pid)
                if cached_m is not None:
                    return cached_m
                if not _valid_pkg(pid):
                    valid_manifest_pid_cache[pid] = False
                    return False
                if model_brand and not _is_pkg_compatible_with_oem_brand(pkgs[pid], model_brand):
                    valid_manifest_pid_cache[pid] = False
                    return False
                valid_manifest_pid_cache[pid] = True
                return True

            new_hwid_map: Dict[str, str] = {}
            new_dch_map: Dict[str, Dict[str, str]] = {}
            new_comp_map: Dict[str, Dict[str, str]] = {}
            new_hwid_map_by_build: Dict[str, Dict[str, str]] = {}
            no_hwid_pkgs: List[str] = []
            manifest_hwids_needing_base = set()

            # A. Saniraj postojeći hwid_map (čuva apsolutni prioritet validnog Base paketa manifesta!)
            for hw_l, pid in old_hwid_map.items():
                hw_norm = str(hw_l).lower()
                if not is_valid_pool_hwid(hw_norm) or hw_norm.startswith("swc\\"):
                    m_fake_hwids += 1
                    continue
                if _valid_for_manifest(pid):
                    pm_cur = pkgs[pid]
                    role_cur = _get_pkg_dch_role(pm_cur)
                    if role_cur == "extension":
                        inf_k = os.path.basename(str(pm_cur.get("inf_name") or "").strip()).lower() or pid
                        new_dch_map.setdefault(hw_norm, {})[inf_k] = pid
                        m_dch_fixed += 1
                        manifest_hwids_needing_base.add(hw_norm)
                    elif role_cur == "software_component":
                        inf_k = os.path.basename(str(pm_cur.get("inf_name") or "").strip()).lower() or pid
                        for cid in (pm_cur.get("component_ids") or []):
                            new_comp_map.setdefault(_normalize_component_id(cid).lower(), {})[inf_k] = pid
                        if not hw_norm.startswith("swc\\"):
                            new_dch_map.setdefault(hw_norm, {})[inf_k] = pid
                        m_dch_fixed += 1
                        manifest_hwids_needing_base.add(hw_norm)
                    else:
                        new_hwid_map[hw_norm] = pid
                else:
                    if not (pid in m_cross_oem_pids):
                        manifest_hwids_needing_base.add(hw_norm)

            # B. Saniraj postojeći dch_hwid_map i component_map
            for hw_l, bucket in old_dch_map.items():
                hw_norm = str(hw_l).lower()
                if not is_valid_pool_hwid(hw_norm):
                    m_fake_hwids += 1
                    continue
                for inf_k, pid in bucket.items():
                    if _valid_for_manifest(pid) and _get_pkg_dch_role(pkgs[pid]) in ("extension", "software_component"):
                        new_dch_map.setdefault(hw_norm, {})[inf_k] = pid
            for cid_l, bucket in old_comp_map.items():
                for inf_k, pid in bucket.items():
                    if _valid_for_manifest(pid):
                        new_comp_map.setdefault(str(cid_l).lower(), {})[inf_k] = pid

            # C. Ako je stari manifest imao prazan hwid_map, ili je imao DCH/no-hwid/Base pakete u packages[]
            had_existing_hmap = bool(old_hwid_map)
            for pid in old_pkgs:
                if not _valid_for_manifest(pid):
                    continue
                pm = pkgs[pid]
                role = _get_pkg_dch_role(pm)
                inf_k = os.path.basename(str(pm.get("inf_name") or "").strip()).lower() or pid
                p_hwids = [h for h in (pm.get("hwids") or []) if is_valid_pool_hwid(h)]
                p_cids = pm.get("component_ids") or []
                if role == "extension":
                    for hw in p_hwids:
                        hw_l = hw.lower()
                        if hw_l.startswith("swc\\"):
                            continue
                        prev = new_dch_map.get(hw_l, {}).get(inf_k)
                        if prev is None or self._is_package_better(pm, pkgs[prev]):
                            new_dch_map.setdefault(hw_l, {})[inf_k] = pid
                elif role == "software_component":
                    for cid in p_cids:
                        cid_l = _normalize_component_id(cid).lower()
                        if cid_l:
                            prev = new_comp_map.get(cid_l, {}).get(inf_k)
                            if prev is None or self._is_package_better(pm, pkgs[prev]):
                                new_comp_map.setdefault(cid_l, {})[inf_k] = pid
                    for hw in p_hwids:
                        if str(hw).upper().startswith("SWC\\"):
                            cid_l = _normalize_component_id(hw).lower()
                            if cid_l:
                                prev = new_comp_map.get(cid_l, {}).get(inf_k)
                                if prev is None or self._is_package_better(pm, pkgs[prev]):
                                    new_comp_map.setdefault(cid_l, {})[inf_k] = pid
                            continue
                        hw_l = hw.lower()
                        prev = new_dch_map.get(hw_l, {}).get(inf_k)
                        if prev is None or self._is_package_better(pm, pkgs[prev]):
                            new_dch_map.setdefault(hw_l, {})[inf_k] = pid
                elif not p_hwids:
                    if pid not in no_hwid_pkgs:
                        no_hwid_pkgs.append(pid)
                elif (not had_existing_hmap) or any(h.lower() in manifest_hwids_needing_base for h in p_hwids):
                    for hw in p_hwids:
                        hw_l = hw.lower()
                        if hw_l.startswith("swc\\"):
                            continue
                        if had_existing_hmap and hw_l not in manifest_hwids_needing_base:
                            continue
                        cur_m = new_hwid_map.get(hw_l)
                        if cur_m is None or self._is_package_better(pm, pkgs[cur_m]):
                            new_hwid_map[hw_l] = pid

            # Ako je neki HWID iz manifesta ostao bez Base paketa nakon izbacivanja Extension-a, popuni iz OEM-kompatibilnog globalnog Base pobednika
            for hw_l in manifest_hwids_needing_base:
                if hw_l in new_hwid_map:
                    continue
                g_pid = hwid_winners.get(hw_l)
                if _valid_for_manifest(g_pid) and _get_pkg_dch_role(pkgs[g_pid]) == "base":
                    new_hwid_map[hw_l] = g_pid

            # D. Saniraj hwid_map_by_build
            for bk, bmap in old_hwid_map_by_build.items():
                cleaned_b = {}
                for hw_l, pid in bmap.items():
                    hw_norm = str(hw_l).lower()
                    if not is_valid_pool_hwid(hw_norm) or hw_norm.startswith("swc\\"):
                        m_fake_hwids += 1
                        continue
                    if not _valid_for_manifest(pid):
                        continue
                    role_b = _get_pkg_dch_role(pkgs[pid])
                    if role_b == "extension":
                        inf_k = os.path.basename(str(pkgs[pid].get("inf_name") or "").strip()).lower() or pid
                        new_dch_map.setdefault(hw_norm, {})[inf_k] = pid
                        m_dch_fixed += 1
                    elif role_b == "software_component":
                        inf_k = os.path.basename(str(pkgs[pid].get("inf_name") or "").strip()).lower() or pid
                        for cid in (pkgs[pid].get("component_ids") or []):
                            new_comp_map.setdefault(_normalize_component_id(cid).lower(), {})[inf_k] = pid
                        m_dch_fixed += 1
                    else:
                        cleaned_b[hw_norm] = pid
                cleaned_b = self._consolidate_manifest_hwid_map_locked(
                    cleaned_b, idx, model_brand=model_brand, valid_pkg_cache=valid_pkg_cache
                )
                if cleaned_b:
                    new_hwid_map_by_build[bk] = cleaned_b

            # E. Konsoliduj duple verzije istog inf_name u hwid_map
            new_hwid_map = self._consolidate_manifest_hwid_map_locked(
                new_hwid_map, idx, model_brand=model_brand, valid_pkg_cache=valid_pkg_cache
            )

            # F. Sastavi sažetu listu jedinstvenih pobedničkih paketa
            new_pkgs: List[str] = []
            seen_new = set()
            ref_stream: List[str] = list(new_hwid_map.values())
            for bmap in new_hwid_map_by_build.values():
                ref_stream.extend(bmap.values())
            for bucket in new_dch_map.values():
                ref_stream.extend(bucket.values())
            for bucket in new_comp_map.values():
                ref_stream.extend(bucket.values())
            ref_stream.extend(no_hwid_pkgs)

            for pid in ref_stream:
                if _valid_for_manifest(pid) and pid not in seen_new:
                    seen_new.add(pid)
                    new_pkgs.append(pid)

            new_total_bytes = sum(int(pkgs[pid].get("size_bytes") or 0) for pid in new_pkgs)
            new_sources = set()
            new_builds = set(manifest.get("os_builds") or [])
            for pid in new_pkgs:
                for s in (pkgs[pid].get("sources") or []):
                    new_sources.add(s)
                for b in _get_pkg_os_builds(pkgs[pid]):
                    new_builds.add(b)
            if manifest.get("oem_pack") and "oem_pack" in (manifest.get("sources") or []):
                new_sources.add("oem_pack")

            changed = (
                new_pkgs != old_pkgs
                or new_hwid_map != old_hwid_map
                or new_total_bytes != old_total_bytes
                or new_dch_map != old_dch_map
                or new_comp_map != old_comp_map
                or new_hwid_map_by_build != old_hwid_map_by_build
            )

            if changed:
                manifest["hwid_map"] = new_hwid_map
                manifest["hwid_map_by_build"] = new_hwid_map_by_build
                manifest["dch_hwid_map"] = new_dch_map
                manifest["component_map"] = new_comp_map
                manifest["packages"] = new_pkgs
                manifest["package_count"] = len(new_pkgs)
                manifest["total_bytes"] = new_total_bytes
                manifest["sources"] = sorted(new_sources)
                manifest["os_builds"] = sorted(b for b in new_builds if b)
                manifest["updated_at"] = datetime.now().isoformat()

                tmp_path = f"{fp}.{uuid.uuid4().hex[:6]}.tmp"
                with open(tmp_path, "w", encoding="utf-8") as mf:
                    json.dump(manifest, mf, indent=2, ensure_ascii=False)
                os.replace(tmp_path, fp)
                self._invalidate_stats_cache()

                manifests_compacted += 1
                diff_pkgs = max(0, len(old_pkgs) - len(new_pkgs))
                diff_bytes = max(0, old_total_bytes - new_total_bytes)
                packages_removed += diff_pkgs
                firmware_removed = max(firmware_removed, len(fw_removed_ids))
                fake_hwids_removed += m_fake_hwids
                dch_misplaced_fixed += m_dch_fixed
                cross_oem_removed += m_cross_oem_removed
                bytes_reclaimed += diff_bytes
                details.append({
                    "model": manifest.get("model") or os.path.splitext(fn)[0],
                    "packages_before": len(old_pkgs),
                    "packages_after": len(new_pkgs),
                    "firmware_removed": m_fw_removed,
                    "fake_hwids_removed": m_fake_hwids,
                    "dch_misplaced_fixed": m_dch_fixed,
                    "cross_oem_removed": m_cross_oem_removed,
                    "bytes_before": old_total_bytes,
                    "bytes_after": new_total_bytes,
                })

        return {
            "status": "ok",
            "idx_changed": idx_changed,
            "manifests_scanned": manifests_scanned,
            "manifests_compacted": manifests_compacted,
            "packages_removed_from_manifests": packages_removed,
            "firmware_removed": firmware_removed,
            "fake_hwids_removed": fake_hwids_removed,
            "dch_misplaced_fixed": dch_misplaced_fixed,
            "cross_oem_removed": cross_oem_removed,
            "bytes_reclaimed_in_manifests": bytes_reclaimed,
            "details": details,
        }

    def compact_manifests(self, prune_orphans: bool = False) -> Dict[str, Any]:
        """
        Migraciona i periodična funkcija za sanaciju i sažimanje `pool_index.json` i svih
        `manifests/*.json` (IMP-97 / IMP-113 / IMP-134 / IMP-135 / IMP-136).
        """
        with self.lock:
            idx = self._ensure_index_loaded()
            res = self._compact_manifests_locked(idx)
            if res.pop("idx_changed", False):
                self._save_index_locked(idx)

        if prune_orphans:
            res["prune"] = self.prune_unused_packages()
        return res

    def sanitize_pool_index_and_manifests(self, prune_orphans: bool = True) -> Dict[str, Any]:
        """
        Korenska sanacija postojećeg `pool_index.json` i svih `manifests/*.json` (IMP-134/135/136):
        uklanja firmware pakete iz svih izvora, lažne `*...` NDI HWID ključeve, izbacuje
        `Extension`/`SoftwareComponent` iz `hwid_winners`/`hwid_map` u `dch_extensions`/`dch_components`,
        uklanja cross-OEM pakete iz manifesta modela i (opciono) briše orphan/firmware pakete sa diska.
        """
        return self.compact_manifests(prune_orphans=prune_orphans)

    def prune_unused_packages(self, max_bundle_age_sec: int = 86400) -> Dict[str, Any]:
        """
        Najpre sažima i sanira postojeće `manifests/*.json` (IMP-97), a zatim briše
        nekorišćene (stare/orphan/blokirane) pakete koje nijedan manifest modela niti trenutni
        indeksi pobednika ne referenciraju, kao i zastarele keširane `.tar` bundle fajlove.
        """
        removed_packages = 0
        freed_bytes = 0
        removed_bundles = 0
        now = time.time()

        with self.lock:
            idx = self._ensure_index_loaded()
            compact_res = self._compact_manifests_locked(idx)
            referenced = set(idx.get("hwid_winners", {}).values())
            for bmap in (idx.get("hwid_winners_by_build") or {}).values():
                if isinstance(bmap, dict):
                    referenced.update(bmap.values())
            for dch_key in ("dch_extensions", "dch_components"):
                for bucket in (idx.get(dch_key) or {}).values():
                    if isinstance(bucket, dict):
                        referenced.update(bucket.values())
            for manifest in self._iter_manifests_locked():
                for pid in (manifest.get("packages") or []):
                    referenced.add(pid)

            for pid in list(idx.get("packages", {}).keys()):
                if pid not in referenced:
                    pmeta = idx["packages"].pop(pid, {})
                    freed_bytes += int(pmeta.get("size_bytes") or 0)
                    pdir = os.path.join(self.packages_dir, pid)
                    if os.path.isdir(pdir):
                        shutil.rmtree(pdir, ignore_errors=True)
                    removed_packages += 1

            # Očisti i eventualne siročiće u packages/ folderu kojih nema u indeksu
            if os.path.isdir(self.packages_dir) and not os.path.islink(self.packages_dir):
                real_pkgs = os.path.realpath(self.packages_dir)
                for entry in os.listdir(self.packages_dir):
                    ep = os.path.join(self.packages_dir, entry)
                    if os.path.islink(ep):
                        continue
                    if os.path.commonpath([real_pkgs, os.path.realpath(ep)]) != real_pkgs:
                        continue
                    if os.path.isdir(ep) and entry not in idx["packages"]:
                        shutil.rmtree(ep, ignore_errors=True)

            # Očisti zastarele bundle-ove (strogo bez symlinkova, bez .tmp fajlova i bez izlaska van bundles_dir)
            if os.path.isdir(self.bundles_dir) and not os.path.islink(self.bundles_dir):
                ttl_s = float(max_bundle_age_sec) if max_bundle_age_sec is not None else (self.bundle_ttl_hours * 3600.0)
                if max_bundle_age_sec == 0:
                    ttl_s = 0.0001
                try:
                    from servishub.config import enforce_directory_lru_quota
                    max_b = int(self.max_bundles_gb * (1024 ** 3)) if self.max_bundles_gb > 0 else None
                    q_res = enforce_directory_lru_quota(
                        self.bundles_dir,
                        max_bytes=max_b,
                        ttl_seconds=ttl_s,
                        paired_extensions={".tar": (".json",)},
                        recursive=False,
                        now=now,
                    )
                    removed_bundles += int(q_res.get("removed_files") or 0)
                    freed_bytes += int(q_res.get("freed_bytes") or 0)
                except Exception:
                    pass

            self._save_index_locked(idx)

        return {
            "status": "ok",
            "removed_packages": removed_packages,
            "removed_bundles": removed_bundles,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "manifests_compacted": int(compact_res.get("manifests_compacted") or 0),
            "firmware_removed": int(compact_res.get("firmware_removed") or 0),
        }

    def _iter_manifests_locked(self) -> Iterable[Dict[str, Any]]:
        if not os.path.isdir(self.manifests_dir):
            return
        for fn in sorted(os.listdir(self.manifests_dir)):
            if not fn.endswith(".json"):
                continue
            fp = os.path.join(self.manifests_dir, fn)
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    yield data
            except Exception:
                continue

    def list_manifests(self) -> List[Dict[str, Any]]:
        with self.lock:
            out = []
            for m in self._iter_manifests_locked():
                pkgs = m.get("packages") or []
                total_b = int(m.get("total_bytes") or 0)
                out.append({
                    "model": m.get("model"),
                    "manufacturer": m.get("manufacturer") or "",
                    "package_count": len(pkgs),
                    "hwids_count": len(m.get("hwid_map") or {}),
                    "sources": m.get("sources") or [],
                    "total_bytes": total_b,
                    "total_mb": round(total_b / (1024 * 1024), 2),
                    "updated_at": m.get("updated_at"),
                    "oem_pack": m.get("oem_pack"),
                })
            out.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
            return out

    def start_background_job(self, kind: str, target_fn, *args, **kwargs) -> Dict[str, Any]:
        job_id = f"dp_{uuid.uuid4().hex[:10]}"
        job_rec = {
            "job_id": job_id,
            "kind": kind,
            "status": "running",
            "started_at": datetime.now().isoformat(),
            "finished_at": None,
            "result": None,
            "error": None,
        }
        with self.lock:
            self.jobs[job_id] = job_rec
            # Zadrži najviše 30 poslednjih poslova
            if len(self.jobs) > 30:
                oldest = list(self.jobs.keys())[:-30]
                for k in oldest:
                    self.jobs.pop(k, None)
        self._invalidate_stats_cache()

        def _runner():
            try:
                res = target_fn(*args, **kwargs)
                with self.lock:
                    job_rec["status"] = "completed"
                    job_rec["result"] = res
                    job_rec["finished_at"] = datetime.now().isoformat()
            except Exception as ex:
                with self.lock:
                    job_rec["status"] = "error"
                    job_rec["error"] = str(ex)
                    job_rec["finished_at"] = datetime.now().isoformat()
            finally:
                self._invalidate_stats_cache()

        threading.Thread(target=_runner, daemon=True).start()
        return dict(job_rec)

    def start_dedup_background_job(self, kind: str, dedup_key: str, target_fn, *args, **kwargs) -> Dict[str, Any]:
        """Pokreće pozadinski posao uz deduplikaciju po ključu (npr. 'oem:dell:latitude_5420')."""
        norm_key = str(dedup_key or "").strip().lower()
        with self.lock:
            existing_id = self._active_dedup_jobs.get(norm_key)
            if existing_id and existing_id in self.jobs:
                existing = self.jobs[existing_id]
                if existing.get("status") == "running":
                    out = dict(existing)
                    out["deduplicated"] = True
                    return out

            job_id = f"dp_{uuid.uuid4().hex[:10]}"
            job_rec = {
                "job_id": job_id,
                "kind": kind,
                "dedup_key": norm_key,
                "status": "running",
                "started_at": datetime.now().isoformat(),
                "finished_at": None,
                "result": None,
                "error": None,
            }
            self.jobs[job_id] = job_rec
            if norm_key:
                self._active_dedup_jobs[norm_key] = job_id
            if len(self.jobs) > 30:
                oldest = list(self.jobs.keys())[:-30]
                for k in oldest:
                    self.jobs.pop(k, None)
        self._invalidate_stats_cache()

        def _runner():
            try:
                res = target_fn(*args, **kwargs)
                with self.lock:
                    job_rec["status"] = "completed"
                    job_rec["result"] = res
                    job_rec["finished_at"] = datetime.now().isoformat()
                    if norm_key and self._active_dedup_jobs.get(norm_key) == job_id:
                        self._active_dedup_jobs.pop(norm_key, None)
            except Exception as ex:
                with self.lock:
                    job_rec["status"] = "error"
                    job_rec["error"] = str(ex)
                    job_rec["finished_at"] = datetime.now().isoformat()
                    if norm_key and self._active_dedup_jobs.get(norm_key) == job_id:
                        self._active_dedup_jobs.pop(norm_key, None)
            finally:
                self._invalidate_stats_cache()

        threading.Thread(target=_runner, daemon=True).start()
        out = dict(job_rec)
        out["deduplicated"] = False
        return out

    def get_active_oem_job(self, manufacturer: str = "", model: str = "") -> Optional[Dict[str, Any]]:
        vendor = detect_oem_vendor(manufacturer, model)
        if not vendor or not model:
            return None
        try:
            clean_m = sanitize_model_pack_name(model).lower()
        except ValueError:
            clean_m = str(model).strip().lower()
        dedup_key = f"oem:{vendor}:{clean_m}"
        with self.lock:
            jid = self._active_dedup_jobs.get(dedup_key)
            if jid and jid in self.jobs and self.jobs[jid].get("status") == "running":
                return dict(self.jobs[jid])
        return None

    def get_stats(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._stats_cache_lock:
            if self._stats_cache is not None and (now - self._stats_cache_ts) < self._stats_cache_ttl:
                return copy.deepcopy(self._stats_cache)
            fallback = copy.deepcopy(self._stats_last_snapshot) if self._stats_last_snapshot is not None else None
            ver_before = self._stats_version

        acquired = self.lock.acquire(blocking=False)
        if not acquired:
            if fallback is not None:
                fallback["stale"] = True
                return fallback
            self.lock.acquire()

        try:
            idx = self._ensure_index_loaded()
            pkgs = idx.get("packages", {})
            total_pool_bytes = sum(int(p.get("size_bytes") or 0) for p in pkgs.values())
            stats = idx.get("stats", {})
            dedup_saved = int(stats.get("dedup_saved_bytes") or 0)
            manifests = self.list_manifests()
            jobs_list = list(reversed(list(self.jobs.values())))[:10]

            source_counts = {"oem_pack": 0, "ms_catalog": 0, "harvest": 0}
            for p in pkgs.values():
                for s in (p.get("sources") or []):
                    if s in source_counts:
                        source_counts[s] += 1

            result = {
                "status": "ok",
                "pool_dir": self.pool_dir,
                "unique_packages": len(pkgs),
                "hwid_winners_count": len(idx.get("hwid_winners", {})),
                "models_count": len(manifests),
                "total_pool_bytes": total_pool_bytes,
                "total_pool_mb": round(total_pool_bytes / (1024 * 1024), 2),
                "dedup_hits": int(stats.get("dedup_hits") or 0),
                "dedup_saved_bytes": dedup_saved,
                "dedup_saved_mb": round(dedup_saved / (1024 * 1024), 2),
                "older_skipped_count": int(stats.get("older_skipped_count") or 0),
                "ingests_count": int(stats.get("ingests_count") or 0),
                "source_counts": source_counts,
                "oem_catalogs": self.catalog_mgr.get_catalog_status(),
                "jobs": jobs_list,
            }
        finally:
            self.lock.release()

        with self._stats_cache_lock:
            self._stats_last_snapshot = copy.deepcopy(result)
            if self._stats_version == ver_before:
                self._stats_cache = copy.deepcopy(result)
                self._stats_cache_ts = time.monotonic()

        return result

    def scan_and_ingest_archives(
        self,
        archives_dir: Optional[str],
        target_archive: Optional[str] = None,
        delete_ingested: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Skenira direktorijum sa Harvest arhivama (.tar/.tar.gz/.tgz/.zip) i automatski
        ingestuje nove ili izmenjene modele u CAS Driver Pool.
        Ako je `delete_ingested=True` (ili `self.delete_ingested_archives=True`),
        nakon SHA-256 verifikovanog ingesta u Pool/packages/ i uspešnog save_index(),
        automatski bezbedno briše sirovi .tar/.tar.gz/.tgz fajl iz Archives/.
        """
        if not archives_dir or os.path.islink(archives_dir) or not os.path.isdir(archives_dir):
            return {
                "status": "ok",
                "archives_dir": archives_dir,
                "scanned": 0,
                "ingested": 0,
                "skipped": 0,
                "deleted_archives": 0,
                "errors": [],
                "details": [],
            }

        eff_delete = self.delete_ingested_archives if delete_ingested is None else bool(delete_ingested)
        real_archives = os.path.realpath(archives_dir)
        target_name = os.path.basename(str(target_archive or "").strip()) if target_archive else None
        supported_exts = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".zip")
        deletable_archive_exts = (".tar", ".tar.gz", ".tgz")

        scanned = 0
        ingested = 0
        skipped = 0
        deleted_archives = 0
        errors: List[Dict[str, Any]] = []
        details: List[Dict[str, Any]] = []

        def _has_paired_harvest_lock(fp: str, base_lbl: str) -> bool:
            """Proverava da li u Archives/ postoji parni .harvest.lock fajl za ovu arhivu (bez lsof)."""
            parent = os.path.dirname(fp)
            fn_name = os.path.basename(fp)
            candidates = [
                os.path.join(parent, f"{fn_name}.harvest.lock"),
                os.path.join(parent, f"{base_lbl}.harvest.lock"),
            ]
            try:
                clean_lbl = sanitize_model_pack_name(base_lbl)
                candidates.append(os.path.join(parent, f"{clean_lbl}.harvest.lock"))
            except ValueError:
                pass
            return any(os.path.exists(c) for c in candidates)

        def _is_archive_stable(fp: str, expected_size: Optional[int] = None, expected_mtime_ns: Optional[int] = None) -> bool:
            """Proverava da li veličina i mtime_ns fajla miruju (bez oslanjanja na lsof u kontejneru)."""
            try:
                st1 = os.lstat(fp)
                if expected_size is not None and int(st1.st_size) != int(expected_size):
                    return False
                if expected_mtime_ns is not None and int(st1.st_mtime_ns) != int(expected_mtime_ns):
                    return False
                if int(st1.st_size) <= 0:
                    return False
                time.sleep(0.05)
                st2 = os.lstat(fp)
                return int(st1.st_size) == int(st2.st_size) and int(st1.st_mtime_ns) == int(st2.st_mtime_ns)
            except OSError:
                return False

        def _safe_delete_archive(
            fp: str,
            lower_name: str,
            base_lbl: str = "",
            expected_size: Optional[int] = None,
            expected_mtime_ns: Optional[int] = None,
        ) -> bool:
            if not eff_delete or not lower_name.endswith(deletable_archive_exts):
                return False
            try:
                if os.path.islink(fp) or not os.path.isfile(fp):
                    return False
                if os.path.commonpath([real_archives, os.path.realpath(fp)]) != real_archives:
                    return False
                if _has_paired_harvest_lock(fp, base_lbl):
                    return False
                if not _is_archive_stable(fp, expected_size=expected_size, expected_mtime_ns=expected_mtime_ns):
                    return False
                os.remove(fp)
                return True
            except (OSError, ValueError):
                return False

        try:
            entries = sorted(os.listdir(archives_dir))
        except OSError as ex:
            return {
                "status": "error",
                "archives_dir": archives_dir,
                "scanned": 0,
                "ingested": 0,
                "skipped": 0,
                "deleted_archives": 0,
                "errors": [{"file": archives_dir, "error": str(ex)}],
                "details": [],
            }

        for fn in entries:
            if not fn or fn.startswith(".") or ".." in fn or "/" in fn or "\\" in fn:
                continue
            if target_name and fn.lower() != target_name.lower():
                continue
            lower_fn = fn.lower()
            if ".tmp" in lower_fn or lower_fn.endswith((".part", ".lock")):
                continue
            if not lower_fn.endswith(supported_exts):
                continue

            full_path = os.path.join(archives_dir, fn)
            if os.path.islink(full_path) or not os.path.isfile(full_path):
                continue
            try:
                if os.path.commonpath([real_archives, os.path.realpath(full_path)]) != real_archives:
                    continue
            except ValueError:
                continue

            scanned += 1
            try:
                st = os.lstat(full_path)
                file_size = int(st.st_size)
                file_mtime_ns = int(st.st_mtime_ns)
            except OSError:
                skipped += 1
                continue
            if file_size <= 0:
                skipped += 1
                continue

            base_name = fn
            for ext in supported_exts:
                if lower_fn.endswith(ext):
                    base_name = fn[: -len(ext)]
                    break
            clean_model = sanitize_model_pack_name(base_name)
            is_generic = is_generic_model_pack_name(clean_model)

            fast_skip = False
            with self.lock:
                idx = self._ensure_index_loaded()
                rec = idx.get("ingested_archives", {}).get(fn)
                if (
                    isinstance(rec, dict)
                    and rec.get("size_bytes") == file_size
                    and rec.get("mtime_ns") == file_mtime_ns
                ):
                    if is_generic or self.has_model_manifest(clean_model):
                        fast_skip = True

            if fast_skip:
                if _safe_delete_archive(
                    full_path,
                    lower_fn,
                    base_lbl=base_name,
                    expected_size=file_size,
                    expected_mtime_ns=file_mtime_ns,
                ):
                    deleted_archives += 1
                skipped += 1
                continue

            try:
                file_sha = _file_sha256(full_path)
            except OSError as ex:
                errors.append({"file": fn, "error": str(ex)})
                continue

            already_done = False
            with self.lock:
                idx = self._ensure_index_loaded()
                rec = idx.get("ingested_archives", {}).get(fn)
                if isinstance(rec, dict) and rec.get("sha256") == file_sha:
                    if is_generic or self.has_model_manifest(clean_model):
                        already_done = True
                        if rec.get("mtime_ns") != file_mtime_ns or rec.get("size_bytes") != file_size:
                            rec["mtime_ns"] = file_mtime_ns
                            rec["size_bytes"] = file_size
                            self._save_index_locked(idx)

            if already_done:
                if _safe_delete_archive(
                    full_path,
                    lower_fn,
                    base_lbl=base_name,
                    expected_size=file_size,
                    expected_mtime_ns=file_mtime_ns,
                ):
                    deleted_archives += 1
                skipped += 1
                continue

            try:
                res = self.ingest_archive(
                    full_path,
                    source="harvest",
                    model=None if is_generic else clean_model,
                )
                with self.lock:
                    idx = self._ensure_index_loaded()
                    idx.setdefault("ingested_archives", {})[fn] = {
                        "sha256": file_sha,
                        "model": None if is_generic else clean_model,
                        "size_bytes": file_size,
                        "mtime_ns": file_mtime_ns,
                        "ingested_at": datetime.now().isoformat(),
                    }
                    self._save_index_locked(idx)
                was_deleted = _safe_delete_archive(
                    full_path,
                    lower_fn,
                    base_lbl=base_name,
                    expected_size=file_size,
                    expected_mtime_ns=file_mtime_ns,
                )
                if was_deleted:
                    deleted_archives += 1
                ingested += 1
                details.append({
                    "file": fn,
                    "model": None if is_generic else clean_model,
                    "ingested_count": res.get("packages_added", 0),
                    "total_units": res.get("units_discovered", 0),
                    "archive_deleted": was_deleted,
                })
            except Exception as ex:
                errors.append({"file": fn, "error": str(ex)})

        if ingested > 0:
            gc.collect()

        return {
            "status": "ok",
            "archives_dir": archives_dir,
            "scanned": scanned,
            "ingested": ingested,
            "skipped": skipped,
            "deleted_archives": deleted_archives,
            "errors": errors,
            "details": details,
        }
