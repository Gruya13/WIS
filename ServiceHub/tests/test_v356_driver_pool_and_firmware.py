"""
tests.test_v356_driver_pool_and_firmware
========================================
Sveobuhvatni jedinični i integracioni testovi za WIS v3.5.6 / ServiceHub v3.7.3:
- IMP-134 (Opcija A): 0% Firmware u Driver Pool-u iz SVIH izvora (harvest, oem_pack, ms_catalog),
  uključujući Class=Firmware, Firmware ClassGuid, UEFI\\RES_* HWID-ove, PRSpbDrv*, *FwUpdate*,
  SurfaceUEFI/SAM/ME/CFU/TouchPad/StorageFwUpdate — uz očuvanje RAM-loaded mikro-firmware
  paketa u Net, Bluetooth, MEDIA i System klasama (Intel Wi-Fi/BT, Intel SST).
- IMP-135: Sanacija _POOL_INF_HWID_RE i INF HWID parsera (uklanjanje lažnih NDI *physical/*tcpcheck
  ključeva, parsiranje [Models] sekcija) + stroga Base vs Extension/SoftwareComponent izolacija
  u hwid_winners, hwid_winners_by_build i manifest["hwid_map"].
- IMP-136: Detekcija OEM brenda (_detect_oem_brand), zabrana cross-OEM zagađenja, apsolutni
  prioritet manifesta modela nad globalnim hwid_winners, SUBSYS_ zaštita, i korenska sanacija
  postojećeg pool_index.json i manifests/*.json (compact_manifests / sanitize_pool_index_and_manifests).
- IMP-130: 15.0s TTL keš u get_stats() i neblokirajući lock.acquire(blocking=False) sa stale=True fallback-om.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest

from servishub.drivers.pool import (
    DriverPoolManager,
    _detect_model_oem_brand,
    _detect_oem_brand,
    _detect_package_oem_brand,
    _is_pkg_compatible_with_oem_brand,
    is_blocked_firmware_inf,
    is_blocked_firmware_package,
    is_blocked_harvest_firmware_package,
    is_valid_pool_hwid,
    parse_inf_metadata,
)


def _write_custom_inf_pkg(
    base_dir: str,
    rel_folder: str,
    inf_name: str,
    hwids: list[str],
    drv_class: str = "Net",
    class_guid: str = "",
    ver: str = "10.0.1.5",
    date_str: str = "05/01/2025",
    provider: str = "Intel",
    cat_name: str = "",
    include_cat: bool = True,
    component_ids: list[str] | None = None,
    extra_sections: str = "",
    extra_files: dict[str, bytes] | None = None,
    sys_payload: bytes = b"MZ_FAKE_DRV_SYS_" * 20,
) -> str:
    pkg_dir = os.path.join(base_dir, rel_folder)
    os.makedirs(pkg_dir, exist_ok=True)
    eff_cat = cat_name or (os.path.splitext(inf_name)[0] + ".cat")
    guid_line = f"ClassGuid={class_guid}\r\n" if class_guid else ""
    model_lines = "\r\n".join(f"%DevDesc{i}%=InstallSec, {hw}" for i, hw in enumerate(hwids))
    comp_section = ""
    if component_ids:
        c_lines = "\r\n".join(f"ComponentIDs={cid}" for cid in component_ids)
        comp_section = f"\r\n[InstallSec.Components]\r\n{c_lines}\r\n"
    str_descs = "\r\n".join(f'DevDesc{i}="Mock Device {i}"' for i in range(len(hwids)))

    inf_text = (
        "[Version]\r\n"
        'Signature="$WINDOWS NT$"\r\n'
        f"Class={drv_class}\r\n"
        f"{guid_line}"
        "Provider=%Mfg%\r\n"
        f"CatalogFile={eff_cat}\r\n"
        f"DriverVer={date_str},{ver}\r\n\r\n"
        "[Manufacturer]\r\n"
        "%Mfg%=Models,NTamd64\r\n\r\n"
        "[Models.NTamd64]\r\n"
        f"{model_lines}\r\n"
        f"{comp_section}"
        f"{extra_sections}\r\n"
        "[Strings]\r\n"
        f'Mfg="{provider}"\r\n'
        f"{str_descs}\r\n"
    )
    with open(os.path.join(pkg_dir, inf_name), "wb") as f:
        f.write(inf_text.encode("utf-8"))
    with open(os.path.join(pkg_dir, os.path.splitext(inf_name)[0] + ".sys"), "wb") as f:
        f.write(sys_payload)
    if include_cat:
        with open(os.path.join(pkg_dir, eff_cat), "wb") as f:
            f.write(b"FAKE_WHQL_CAT_SIG_" * 12)
    if extra_files:
        for fn, data in extra_files.items():
            fp = os.path.join(pkg_dir, fn)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "wb") as ef:
                ef.write(data)
    return pkg_dir


class TestIMP134OptionAZeroFirmwareAllSources(unittest.TestCase):
    """IMP-134 (Opcija A): 0% Firmware iz SVIH izvora (harvest, oem_pack, ms_catalog) bez blokiranja RAM mikro-firmware-a."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="wis_v356_imp134_")
        self.pool = DriverPoolManager(pool_dir=os.path.join(self.tmp_dir, "pool"))

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_firmware_blocked_across_harvest_oem_pack_and_ms_catalog(self):
        cases = [
            ("cls_fw", "DellSystemBios.inf", "Firmware", "", [r"ACPI\DLL0001"], ""),
            ("guid_fw", "VendorBiosCap.inf", "System", "{f2e7dd72-6468-4e36-b6f1-6488f42c1b52}", [r"ACPI\PNP0C09"], ""),
            ("uefi_res", "CapsuleUpdate.inf", "System", "", [r"UEFI\RES_{12345678-1111-2222-3333-444455556666}"], ""),
            ("prspb", "PRSpbDrv.inf", "System", "", [r"ACPI\INT3400"], ""),
            ("fwupd", "RealtekCamFwUpdate.inf", "Camera", "", [r"USB\VID_0BDA&PID_5689"], ""),
            ("s_uefi", "SurfaceUEFI_2107.inf", "System", "", [r"ACPI\MSHW0001"], ""),
            ("s_sam", "SurfaceSAM.inf", "System", "", [r"ACPI\MSHW0002"], ""),
            ("s_me", "SurfaceME.inf", "System", "", [r"ACPI\MSHW0003"], ""),
            ("s_tp", "SurfaceTouchPadProcessorUpdate.inf", "HIDClass", "", [r"HID\VEN_MSHW&DEV_0004"], ""),
            ("s_cfu", "SurfaceCFUOverHid.inf", "HIDClass", "", [r"HID\VEN_MSHW&DEV_0005"], ""),
            ("s_st", "SurfaceStorageFwUpdate.inf", "DiskDrive", "", [r"NVME\VEN_1414&DEV_0006"], ""),
            ("cat_prspb", "NeutralDrv.inf", "System", "", [r"ACPI\INT3401"], "PRSpbDrv_x64.cat"),
        ]

        for source_name in ("harvest", "oem_pack", "ms_catalog"):
            src_dir = os.path.join(self.tmp_dir, f"src_{source_name}")
            for folder, inf_n, cls_n, guid_n, hws, cat_n in cases:
                _write_custom_inf_pkg(
                    src_dir,
                    folder,
                    inf_n,
                    hws,
                    drv_class=cls_n,
                    class_guid=guid_n,
                    cat_name=cat_n,
                    provider="OEM",
                )
            res = self.pool.ingest_directory(src_dir, source=source_name, model="ThinkPad_T14_Gen_3")
            self.assertEqual(res["packages_added"], 0, f"Izvor {source_name} ne sme ubaciti firmware pakete!")
            self.assertEqual(res["rejected_count"], len(cases), f"Izvor {source_name} mora odbiti svih {len(cases)} firmware paketa!")

        idx = self.pool._ensure_index_loaded()
        self.assertEqual(idx["packages"], {})
        self.assertEqual(idx["hwid_winners"], {})

        # Provera is_blocked_firmware_package / is_blocked_harvest_firmware_package za oem_pack i ms_catalog
        for src in ("oem_pack", "ms_catalog", "harvest"):
            self.assertTrue(
                is_blocked_firmware_package({"inf_name": "PRSpbDrv.inf", "driver_class": "System", "sources": [src]})
            )
            self.assertTrue(
                is_blocked_harvest_firmware_package({
                    "inf_name": "Capsule.inf",
                    "driver_class": "System",
                    "hwids": [r"UEFI\RES_{AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE}"],
                    "sources": [src],
                })
            )

        # delta_check blokira i UEFI\RES_* i PRSpbDrv*
        dc = self.pool.delta_check(
            model="ThinkPad_T14_Gen_3",
            packages=[
                {"inf_name": "Capsule.inf", "driver_class": "System", "hwids": [r"UEFI\RES_{1111-2222}"]},
                {"inf_name": "PRSpbDrv.inf", "driver_class": "System", "hwids": [r"ACPI\INT3400"]},
            ],
        )
        self.assertEqual(dc["missing_infs"], [])
        self.assertEqual(len(dc["blocked_infs"]), 2)
        self.assertFalse(dc["harvest_needed"])

    def test_ram_loaded_micro_firmware_in_net_bt_media_system_is_NOT_blocked(self):
        """Intel Wi-Fi/BT/SST paketi sa .bin/.fw/.sfi mikro-firmware fajlovima MORAJU proći!"""
        src = os.path.join(self.tmp_dir, "ram_fw_ok")
        _write_custom_inf_pkg(
            src,
            "intel_wifi",
            "Netwtw14.inf",
            [r"PCI\VEN_8086&DEV_51F1&SUBSYS_00948086"],
            drv_class="Net",
            provider="Intel",
            extra_files={"iwlwifi-ty-a0-gf-a0-72.ucode": b"WIFI_RAM_FW" * 10, "Netwtw14.DAT": b"DAT" * 10},
        )
        _write_custom_inf_pkg(
            src,
            "intel_bt",
            "ibtusb.inf",
            [r"USB\VID_8087&PID_0033"],
            drv_class="Bluetooth",
            provider="Intel Corporation",
            extra_files={"ibt-0040-0041.sfi": b"BT_RAM_FW" * 10, "ibt-0040-0041.ddc": b"DDC" * 10},
        )
        _write_custom_inf_pkg(
            src,
            "intel_sst",
            "IntcAudioBus.inf",
            [r"PCI\VEN_8086&DEV_51C8"],
            drv_class="MEDIA",
            provider="Intel(R) Corporation",
            extra_files={"dsp_fw_release.bin": b"SST_DSP_FW" * 10},
        )
        _write_custom_inf_pkg(
            src,
            "intel_sys",
            "IntcOED.inf",
            [r"INTELAUDIO\FUNC_01&VEN_8086&DEV_2815"],
            drv_class="System",
            provider="Intel",
            extra_files={"IntcOED.bin": b"OED_RAM_FW" * 10},
        )

        res = self.pool.ingest_directory(src, source="oem_pack", model="ThinkPad_T14_Gen_3", manufacturer="Lenovo")
        self.assertEqual(res["packages_added"], 4)
        self.assertEqual(res["rejected_count"], 0)

        bundle = self.pool.build_bundle_tar(model="ThinkPad_T14_Gen_3")
        self.assertTrue(bundle["available"])
        self.assertEqual(bundle["package_count"], 4)


class TestIMP135InfHwidParserAndBaseVsExtensionIsolation(unittest.TestCase):
    """IMP-135: Sanacija _POOL_INF_HWID_RE / parse_inf_metadata + stroga Base vs Extension/SoftwareComponent izolacija."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="wis_v356_imp135_")
        self.pool = DriverPoolManager(pool_dir=os.path.join(self.tmp_dir, "pool"))

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_inf_parser_rejects_fake_ndi_star_keys_and_keeps_real_pnp_acpi_ids(self):
        fake_ndi_addreg = (
            "\r\n[InstallSec.NT]\r\n"
            "AddReg = NdiParams.AddReg\r\n"
            "\r\n[NdiParams.AddReg]\r\n"
            'HKR, Ndi\\params\\*PhysicalMediaType, ParamDesc, 0, "Physical Media"\r\n'
            'HKR, Ndi\\params\\*MediaType, ParamDesc, 0, "Media Type"\r\n'
            'HKR, Ndi\\params\\*TCPChecksumOffloadIPv4, ParamDesc, 0, "TCP"\r\n'
            'HKR, Ndi\\params\\*UDPChecksumOffloadIPv4, ParamDesc, 0, "UDP"\r\n'
            'HKR, Ndi\\params\\*IPChecksumOffloadIPv4, ParamDesc, 0, "IP"\r\n'
            'HKR, Ndi\\params\\*FlowControl, ParamDesc, 0, "Flow"\r\n'
            'HKR, Ndi\\params\\*JumboPacket, ParamDesc, 0, "Jumbo"\r\n'
            'HKR, Ndi\\params\\*WakeOnMagicPacket, ParamDesc, 0, "WoL"\r\n'
            'HKR, Ndi\\params\\*Virtual, ParamDesc, 0, "Virt"\r\n'
            'HKR, Ndi\\params\\*LsoV2IPv4, ParamDesc, 0, "LSO"\r\n'
            'HKR, Ndi\\params\\*InterruptModeration, ParamDesc, 0, "IntMod"\r\n'
        )
        valid_hwids = [
            r"PCI\VEN_8086&DEV_15F3&SUBSYS_00018086",
            r"*PNP0C09",
            r"*INT3400",
            r"*INTC1078",
            r"*ACPI0003",
            r"*IBM0068",
            r"*LEN0071",
            r"*HPQ6001",
            r"*DLL0945",
            r"*SYN3221",
            r"*ETD0108",
            r"*ELN0100",
            r"*SMO1200",
            r"*NTC0702",
            r"*IFX0102",
            r"*MSF0001",
        ]
        pkg_dir = _write_custom_inf_pkg(
            self.tmp_dir,
            "ndi_test",
            "e2f68.inf",
            valid_hwids,
            drv_class="Net",
            provider="Intel",
            extra_sections=fake_ndi_addreg,
        )
        meta = parse_inf_metadata(os.path.join(pkg_dir, "e2f68.inf"))
        self.assertIsNotNone(meta)
        extracted = {h.upper() for h in meta["hwids"]}

        for expected_hw in valid_hwids:
            self.assertIn(expected_hw.upper(), extracted, f"Pravi HWID {expected_hw} mora biti izvučen!")

        for fake_hw in (
            "*PHYSICAL", "*MEDIATYP", "*TCPCHECK", "*UDPCHECK", "*IPCHECKS",
            "*FLOWCONT", "*JUMBOPAC", "*WAKEONMA", "*VIRTUAL", "*LSOV2IPV", "*INTERRUP",
        ):
            self.assertNotIn(fake_hw, extracted, f"Lažni NDI ključ {fake_hw} ne sme biti u HWID listi!")
            self.assertFalse(is_valid_pool_hwid(fake_hw))

        for good_star in ("*PNP0C09", "*INT3400", "*ACPI0003", "*LEN0071", "*HPQ6001", "*DLL0945", "*MSF0001"):
            self.assertTrue(is_valid_pool_hwid(good_star))

    def test_extension_and_software_component_never_enter_hwid_winners_or_override_base(self):
        hw_audio = r"HDAUDIO\FUNC_01&VEN_10EC&DEV_0256&SUBSYS_103C880D"
        hw_sol = r"PCI\VEN_8086&DEV_A0E3&SUBSYS_880D103C"

        # 1. Prvo ingestujemo noviji Extension (Class=Extension, oem_pack) PRE Base drajvera!
        ext_src = os.path.join(self.tmp_dir, "ext_first")
        _write_custom_inf_pkg(
            ext_src,
            "hp_ext",
            "HDX_HpExt_RTK_FORTE2.inf",
            [hw_audio],
            drv_class="Extension",
            ver="6.0.9900.1",
            date_str="12/01/2025",
            provider="HP Inc.",
            component_ids=[r"SWC\VEN_10EC&HP_FORTE_APO"],
            sys_payload=b"EXT_FORTE" * 20,
        )
        _write_custom_inf_pkg(
            ext_src,
            "sol_ext",
            "SOLLMSExtension.inf",
            [hw_sol],
            drv_class="Extension",
            ver="25.0.0.1",
            date_str="12/01/2025",
            provider="Intel",
            sys_payload=b"SOL_EXT" * 20,
        )
        _write_custom_inf_pkg(
            ext_src,
            "apo_swc",
            "HpForteAPO.inf",
            [r"SWC\VEN_10EC&HP_FORTE_APO"],
            drv_class="SoftwareComponent",
            ver="14.0.0.1",
            date_str="12/01/2025",
            provider="HP Inc.",
            sys_payload=b"APO_SWC" * 20,
        )
        self.pool.ingest_directory(ext_src, source="oem_pack", model="HP_EliteBook_840_G8", manufacturer="HP", os_build="26100")

        idx = self.pool._ensure_index_loaded()
        self.assertNotIn(hw_audio.lower(), idx["hwid_winners"])
        self.assertNotIn(hw_sol.lower(), idx["hwid_winners"])
        self.assertIn(hw_audio.lower(), idx["dch_extensions"])
        self.assertIn(hw_sol.lower(), idx["dch_extensions"])
        self.assertIn(r"swc\ven_10ec&hp_forte_apo", idx["dch_components"])

        # 2. Zatim ingestujemo stariji Base drajver (harvest) — MORA ući u hwid_winners i manifest["hwid_map"]!
        base_src = os.path.join(self.tmp_dir, "base_after")
        _write_custom_inf_pkg(
            base_src,
            "hp_base",
            "HDXACPHPBNB.inf",
            [hw_audio],
            drv_class="MEDIA",
            ver="6.0.9400.1",
            date_str="01/15/2024",
            provider="Realtek",
            sys_payload=b"BASE_HP_AUD" * 20,
        )
        _write_custom_inf_pkg(
            base_src,
            "mesrl_base",
            "mesrl.inf",
            [hw_sol],
            drv_class="Ports",
            ver="22.1.0.1",
            date_str="01/15/2024",
            provider="Intel",
            sys_payload=b"BASE_MESRL" * 20,
        )
        res_base = self.pool.ingest_directory(
            base_src, source="harvest", model="HP_EliteBook_840_G8", manufacturer="HP", os_build="26100"
        )
        self.assertEqual(res_base["packages_added"], 2)

        idx2 = self.pool._ensure_index_loaded()
        self.assertEqual(idx2["packages"][idx2["hwid_winners"][hw_audio.lower()]]["inf_name"], "HDXACPHPBNB.inf")
        self.assertEqual(idx2["packages"][idx2["hwid_winners"][hw_sol.lower()]]["inf_name"], "mesrl.inf")
        self.assertEqual(
            idx2["packages"][idx2["hwid_winners_by_build"]["26100"][hw_audio.lower()]]["inf_name"],
            "HDXACPHPBNB.inf",
        )

        man = self.pool._find_manifest_for_model("HP_EliteBook_840_G8")
        self.assertEqual(idx2["packages"][man["hwid_map"][hw_audio.lower()]]["inf_name"], "HDXACPHPBNB.inf")
        self.assertEqual(idx2["packages"][man["hwid_map"][hw_sol.lower()]]["inf_name"], "mesrl.inf")

        # resolve_device_hwids vraća isključivo Base drajvere
        resolved = self.pool.resolve_device_hwids([hw_audio, hw_sol], model="HP_EliteBook_840_G8")
        res_infs = {m["inf_name"] for m in resolved["matches"]}
        self.assertEqual(res_infs, {"HDXACPHPBNB.inf", "mesrl.inf"})

        # build_bundle_tar za missing audio vraća Base + Extension + SoftwareComponent zajedno
        b = self.pool.build_bundle_tar(model="HP_EliteBook_840_G8", missing_hwids=[hw_audio], os_build="26100")
        self.assertTrue(b["available"])
        self.assertEqual(
            {p["inf_name"] for p in b["packages"]},
            {"HDXACPHPBNB.inf", "HDX_HpExt_RTK_FORTE2.inf", "HpForteAPO.inf"},
        )


class TestIMP136CrossOemIsolationManifestPriorityAndSanitization(unittest.TestCase):
    """IMP-136: _detect_oem_brand, apsolutni prioritet manifesta, OEM izolacija, SUBSYS_ zaštita, sanacija."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="wis_v356_imp136_")
        self.pool = DriverPoolManager(pool_dir=os.path.join(self.tmp_dir, "pool"))

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_detect_oem_brand_models_mtm_packages_and_neutral_vendors(self):
        # Lenovo modeli + MTM
        for m in ("ThinkPad_T14_Gen_3", "20W00050GE", "21AH0012YA", "82X70012EU", "83A1", "11DT0005GE", "12CE", "13A0"):
            self.assertEqual(_detect_model_oem_brand(m), "lenovo", f"Model {m} mora biti lenovo")

        # HP modeli
        for m in ("HP_EliteBook_840_G8", "ProBook_450_G10", "ZBook_Firefly_14_G9", "ProDesk_600_G6", "EliteDesk_800_G6", "HP_mt45", "mt45"):
            self.assertEqual(_detect_model_oem_brand(m), "hp", f"Model {m} mora biti hp")

        # Dell modeli
        for m in ("Latitude_5420", "OptiPlex_7090", "Precision_5570", "Dell_Pro_14_PC14250"):
            self.assertEqual(_detect_model_oem_brand(m), "dell", f"Model {m} mora biti dell")

        # Ostali brendovi
        self.assertEqual(_detect_model_oem_brand("Surface_Laptop_7_2107"), "microsoft")
        self.assertEqual(_detect_model_oem_brand("Vivobook_Go_E1504FA"), "asus")
        self.assertEqual(_detect_model_oem_brand("TravelMate_P4"), "acer")
        self.assertEqual(_detect_model_oem_brand("LIFEBOOK_E5411"), "fujitsu")
        self.assertEqual(_detect_model_oem_brand("MSI_Prestige_14"), "msi")
        self.assertEqual(_detect_model_oem_brand("Dynabook_Tecra_A40"), "dynabook")

        # Negativni testovi za lažne MTM / ekstenzije / neutralne modele
        self.assertEqual(_detect_oem_brand("Driver_2025_Win11_21H2.inf"), "")
        self.assertEqual(_detect_oem_brand("package_20H2.msi"), "")
        self.assertEqual(_detect_model_oem_brand("System_Product_Name"), "")

        # Paketi sa eksplicitnim OEM brendom
        self.assertEqual(_detect_package_oem_brand({"provider": "Realtek", "inf_name": "hdxacpdell.inf"}), "dell")
        self.assertEqual(_detect_package_oem_brand({"provider": "Qualcomm", "inf_name": "wwanconfig.inf"}), "dell")
        self.assertEqual(_detect_package_oem_brand({"provider": "Waves", "inf_name": "wavesapo9de.inf"}), "dell")
        self.assertEqual(_detect_package_oem_brand({"provider": "Realtek", "inf_name": "rtdusbad_dell.inf"}), "dell")
        self.assertEqual(_detect_package_oem_brand({"provider": "HP Inc.", "inf_name": "wwancomdriver.inf"}), "hp")
        self.assertEqual(_detect_package_oem_brand({"provider": "Realtek", "inf_name": "HDXACPHPBNB.inf"}), "hp")
        self.assertEqual(_detect_package_oem_brand({"provider": "Realtek", "inf_name": "HDX_HpExt_RTK_FORTE2.inf"}), "hp")
        self.assertEqual(_detect_package_oem_brand({"provider": "Lenovo", "inf_name": "hdxacplnv.inf"}), "lenovo")

        # Neutralni vendori moraju vratiti "" i biti kompatibilni sa svakim OEM-om
        for prov, inf_n in (
            ("Intel Corporation", "Netwtw14.inf"),
            ("Realtek Semiconductor Corp.", "rtkvhd64.inf"),
            ("Advanced Micro Devices, Inc.", "u0401234.inf"),
            ("NVIDIA", "nv_disp.inf"),
            ("Synaptics", "SynPD.inf"),
            ("ELAN", "ETD.inf"),
            ("Broadcom", "bcbtums.inf"),
            ("Qualcomm", "qcwlan64.inf"),
        ):
            pmeta = {"provider": prov, "inf_name": inf_n}
            self.assertEqual(_detect_package_oem_brand(pmeta), "", f"{prov}/{inf_n} mora biti neutralan!")
            self.assertTrue(_is_pkg_compatible_with_oem_brand(pmeta, "lenovo"))
            self.assertTrue(_is_pkg_compatible_with_oem_brand(pmeta, "hp"))
            self.assertTrue(_is_pkg_compatible_with_oem_brand(pmeta, "dell"))

    def test_absolute_manifest_priority_and_cross_oem_blocking(self):
        hw_audio = r"HDAUDIO\FUNC_01&VEN_10EC&DEV_0256"
        hw_wwan = r"USB\VID_2C7C&PID_0800"
        hw_wifi = r"PCI\VEN_8086&DEV_51F0&SUBSYS_00908086"

        # 1. Dell OEM pack (has_cat=True, noviji datum) ulazi u Pool za Dell Latitude 5420
        dell_src = os.path.join(self.tmp_dir, "dell_oem")
        _write_custom_inf_pkg(
            dell_src, "dell_aud", "hdxacpdell.inf", [hw_audio],
            drv_class="MEDIA", ver="6.0.9800.1", date_str="11/01/2025",
            provider="Realtek", sys_payload=b"DELL_AUD" * 30,
        )
        _write_custom_inf_pkg(
            dell_src, "dell_wwan", "wwanconfig.inf", [hw_wwan],
            drv_class="Net", ver="3.5.0.1", date_str="11/01/2025",
            provider="Dell Inc.", sys_payload=b"DELL_WWAN" * 30,
        )
        _write_custom_inf_pkg(
            dell_src, "intel_wifi", "Netwtw14.inf", [hw_wifi],
            drv_class="Net", ver="23.100.0.4", date_str="10/01/2025",
            provider="Intel", sys_payload=b"INTEL_WIFI" * 30,
        )
        self.pool.ingest_directory(dell_src, source="oem_pack", model="Latitude_5420", manufacturer="Dell")

        # 2. Lenovo harvest paket (stariji datum, source=harvest) ulazi za Lenovo MTM 21AH0012YA
        # NE SME biti older_skipped zbog Dell oem_pack pobednika i NE SME povući Dell paket u Lenovo manifest!
        lnv_src = os.path.join(self.tmp_dir, "lnv_harvest")
        _write_custom_inf_pkg(
            lnv_src, "lnv_aud", "hdxacplnv.inf", [hw_audio],
            drv_class="MEDIA", ver="6.0.9300.1", date_str="02/01/2024",
            provider="Lenovo", sys_payload=b"LNV_AUD" * 30,
        )
        res_lnv = self.pool.ingest_directory(lnv_src, source="harvest", model="21AH0012YA", manufacturer="Lenovo")
        self.assertEqual(res_lnv["packages_added"], 1)
        self.assertEqual(res_lnv["older_skipped"], 0)

        # 3. Apsolutni prioritet manifesta + OEM izolacija u resolve_device_hwids i build_bundle_tar:
        # - za hw_audio: Lenovo dobija hdxacplnv.inf iz svog manifesta (NE hdxacpdell.inf!)
        # - za hw_wwan: Lenovo NE DOBIJA Dell wwanconfig.inf iz globalnog fallback-a (unmatched!)
        # - za hw_wifi: Lenovo DOBIJA neutralni Intel Netwtw14.inf iz globalnog fallback-a!
        resolved = self.pool.resolve_device_hwids([hw_audio, hw_wwan, hw_wifi], model="21AH0012YA")
        by_hw = {m["hwid"]: m["inf_name"] for m in resolved["matches"]}
        self.assertEqual(by_hw.get(hw_audio), "hdxacplnv.inf")
        self.assertEqual(by_hw.get(hw_wifi), "Netwtw14.inf")
        self.assertIn(hw_wwan, resolved["unmatched"])

        b_miss = self.pool.build_bundle_tar(model="21AH0012YA", missing_hwids=[hw_audio, hw_wwan, hw_wifi])
        self.assertTrue(b_miss["available"])
        self.assertEqual({p["inf_name"] for p in b_miss["packages"]}, {"hdxacplnv.inf", "Netwtw14.inf"})
        self.assertIn(hw_wwan, b_miss["missing_unmatched_hwids"])

        # 4. Čak i kad neutralni noviji oem_pack uđe u globalni hwid_winners, manifest Lenovo modela zadržava svoj paket!
        neu_src = os.path.join(self.tmp_dir, "neu_audio")
        _write_custom_inf_pkg(
            neu_src, "neu_aud", "rtkvhd64.inf", [hw_audio],
            drv_class="MEDIA", ver="6.0.9999.1", date_str="12/15/2025",
            provider="Realtek", sys_payload=b"NEU_AUD" * 30,
        )
        self.pool.ingest_directory(neu_src, source="oem_pack", model="OptiPlex_7090", manufacturer="Dell")

        b_full = self.pool.build_bundle_tar(model="21AH0012YA")
        self.assertTrue(b_full["available"])
        self.assertEqual({p["inf_name"] for p in b_full["packages"]}, {"hdxacplnv.inf"})

        b_all = self.pool.build_bundle_tar(model="21AH0012YA", all_hwids=[hw_audio])
        self.assertEqual({p["inf_name"] for p in b_all["packages"]}, {"hdxacplnv.inf"})

    def test_subsys_specific_match_always_beats_generic_without_subsys(self):
        hw_generic = r"PCI\VEN_10EC&DEV_0256"
        hw_subsys = r"PCI\VEN_10EC&DEV_0256&SUBSYS_17AA3801"
        hw_client = r"PCI\VEN_10EC&DEV_0256&SUBSYS_17AA3801&REV_1000"

        # Generički paket je noviji oem_pack, a SUBSYS paket je stariji harvest
        src_gen = os.path.join(self.tmp_dir, "sub_gen")
        src_spec = os.path.join(self.tmp_dir, "sub_spec")
        _write_custom_inf_pkg(
            src_gen, "gen", "rtk_generic.inf", [hw_generic],
            drv_class="MEDIA", ver="6.0.9900.1", date_str="12/01/2025",
            provider="Realtek", sys_payload=b"GEN_AUD" * 20,
        )
        _write_custom_inf_pkg(
            src_spec, "spec", "rtk_subsys_lnv.inf", [hw_subsys],
            drv_class="MEDIA", ver="6.0.9200.1", date_str="01/01/2024",
            provider="Realtek", sys_payload=b"SPEC_AUD" * 20,
        )
        # Manifest modela ima samo generički, dok global ima specifični SUBSYS
        self.pool.ingest_directory(src_gen, source="oem_pack", model="ThinkPad_T14_Gen_3", manufacturer="Lenovo")
        self.pool.ingest_directory(src_spec, source="harvest")

        res_r = self.pool.resolve_device_hwids([hw_client], model="ThinkPad_T14_Gen_3")
        self.assertEqual(len(res_r["matches"]), 1)
        self.assertEqual(res_r["matches"][0]["inf_name"], "rtk_subsys_lnv.inf")

        b = self.pool.build_bundle_tar(model="ThinkPad_T14_Gen_3", missing_hwids=[hw_client])
        self.assertTrue(b["available"])
        self.assertEqual([p["inf_name"] for p in b["packages"]], ["rtk_subsys_lnv.inf"])

    def test_sanitize_pool_index_and_manifests_cleans_all_pollution_types(self):
        hw_audio = r"HDAUDIO\FUNC_01&VEN_10EC&DEV_0256&SUBSYS_17AA3801"
        hw_wifi = r"PCI\VEN_8086&DEV_51F0&SUBSYS_00908086"
        hw_wwan = r"USB\VID_2C7C&PID_0800"

        # Napravi validne pakete na disku
        src = os.path.join(self.tmp_dir, "san_src")
        _write_custom_inf_pkg(
            src, "base_aud", "rtkvhd64.inf", [hw_audio],
            drv_class="MEDIA", ver="6.0.9500.1", date_str="03/01/2025",
            provider="Realtek", sys_payload=b"BASE_AUD" * 20,
        )
        _write_custom_inf_pkg(
            src, "ext_aud", "RealtekExt.inf", [hw_audio],
            drv_class="Extension", ver="6.0.9600.1", date_str="06/01/2025",
            provider="Realtek", sys_payload=b"EXT_AUD" * 20,
        )
        _write_custom_inf_pkg(
            src, "dell_aud", "hdxacpdell.inf", [hw_wwan],
            drv_class="MEDIA", ver="6.0.9700.1", date_str="07/01/2025",
            provider="Dell Inc.", sys_payload=b"DELL_AUD" * 20,
        )
        _write_custom_inf_pkg(
            src, "wifi", "Netwtw14.inf", [hw_wifi],
            drv_class="Net", ver="23.100.0.1", date_str="05/01/2025",
            provider="Intel", sys_payload=b"WIFI" * 20,
        )
        self.pool.ingest_directory(src, source="oem_pack")

        idx = self.pool._ensure_index_loaded()
        by_inf = {pm["inf_name"]: pid for pid, pm in idx["packages"].items()}
        base_aud_pid = by_inf["rtkvhd64.inf"]
        ext_aud_pid = by_inf["RealtekExt.inf"]
        dell_pid = by_inf["hdxacpdell.inf"]
        wifi_pid = by_inf["Netwtw14.inf"]

        # Ručno ubacimo 2 zagađena firmware paketa (jedan oem_pack Class=Firmware, drugi ms_catalog PRSpbDrv)
        fw_oem_pid = "a" * 64
        fw_ms_pid = "b" * 64
        for pid, inf_n, cls_n, src_n, hw in (
            (fw_oem_pid, "SurfaceUEFI.inf", "Firmware", "oem_pack", r"UEFI\RES_{1111}"),
            (fw_ms_pid, "PRSpbDrv.inf", "System", "ms_catalog", r"ACPI\INT3400"),
        ):
            pdir = os.path.join(self.pool.packages_dir, pid)
            os.makedirs(pdir, exist_ok=True)
            with open(os.path.join(pdir, inf_n), "w", encoding="utf-8") as f:
                f.write(f"[Version]\nClass={cls_n}\n")
            idx["packages"][pid] = {
                "pkg_id": pid,
                "inf_name": inf_n,
                "inf_stem": os.path.splitext(inf_n)[0],
                "driver_class": cls_n,
                "provider": "Vendor",
                "driver_ver": "1.0.0.0",
                "driver_date": "2025-01-01",
                "has_cat": True,
                "hwids": [hw],
                "size_bytes": 4096,
                "sources": [src_n],
            }

        # Simuliramo teško zagađeni pool_index.json:
        # - lažni NDI HWID-ovi u paketu i hwid_winners (*physical, *tcpcheck)
        # - Extension (RealtekExt.inf) pregazio Base (rtkvhd64.inf) u hwid_winners i hwid_winners_by_build
        # - Firmware paketi iz oem_pack i ms_catalog u hwid_winners
        idx["packages"][wifi_pid]["hwids"].extend(["*PHYSICAL", "*TCPCHECK"])
        idx["hwid_winners"]["*physical"] = wifi_pid
        idx["hwid_winners"]["*tcpcheck"] = wifi_pid
        idx["hwid_winners"][hw_audio.lower()] = ext_aud_pid
        idx["hwid_winners"][r"uefi\res_{1111}"] = fw_oem_pid
        idx["hwid_winners"][r"acpi\int3400"] = fw_ms_pid
        idx["hwid_winners_by_build"]["26100"] = {
            hw_audio.lower(): ext_aud_pid,
            "*mediatyp": wifi_pid,
        }
        self.pool._save_index_locked(idx)

        # Simuliramo zagađeni Lenovo manifest: firmware + lažni *physical + Extension u hwid_map + Dell paket!
        m_path = self.pool._manifest_path("ThinkPad_T14_Gen_3")
        with open(m_path, "w", encoding="utf-8") as mf:
            json.dump({
                "model": "ThinkPad_T14_Gen_3",
                "manufacturer": "Lenovo",
                "hwid_map": {
                    hw_audio.lower(): ext_aud_pid,
                    hw_wifi.lower(): wifi_pid,
                    hw_wwan.lower(): dell_pid,
                    "*physical": wifi_pid,
                    r"acpi\int3400": fw_ms_pid,
                },
                "packages": [ext_aud_pid, base_aud_pid, wifi_pid, dell_pid, fw_oem_pid, fw_ms_pid],
                "sources": ["oem_pack", "ms_catalog"],
                "total_bytes": 999999,
            }, mf)

        # Pokreni korensku sanaciju!
        san_res = self.pool.sanitize_pool_index_and_manifests(prune_orphans=True)
        self.assertEqual(san_res["status"], "ok")
        self.assertGreaterEqual(san_res["firmware_removed"], 2)
        self.assertGreaterEqual(san_res["fake_hwids_removed"], 4)
        self.assertGreaterEqual(san_res["dch_misplaced_fixed"], 2)
        self.assertGreaterEqual(san_res["cross_oem_removed"], 1)
        self.assertEqual(san_res["manifests_compacted"], 1)

        # Proveri očišćeni pool_index.json
        clean_idx = self.pool._ensure_index_loaded()
        self.assertNotIn(fw_oem_pid, clean_idx["packages"])
        self.assertNotIn(fw_ms_pid, clean_idx["packages"])
        self.assertFalse(os.path.exists(os.path.join(self.pool.packages_dir, fw_oem_pid)))
        self.assertFalse(os.path.exists(os.path.join(self.pool.packages_dir, fw_ms_pid)))
        self.assertNotIn("*physical", clean_idx["hwid_winners"])
        self.assertNotIn("*tcpcheck", clean_idx["hwid_winners"])
        self.assertNotIn("*PHYSICAL", clean_idx["packages"][wifi_pid]["hwids"])
        # Base rtkvhd64.inf je vraćen kao pobednik u hwid_winners, a RealtekExt.inf je u dch_extensions!
        self.assertEqual(clean_idx["hwid_winners"][hw_audio.lower()], base_aud_pid)
        self.assertEqual(clean_idx["dch_extensions"][hw_audio.lower()]["realtekext.inf"], ext_aud_pid)
        self.assertNotIn("*mediatyp", clean_idx.get("hwid_winners_by_build", {}).get("26100", {}))

        # Proveri očišćeni Lenovo manifest
        with open(m_path, "r", encoding="utf-8") as mf:
            clean_m = json.load(mf)
        self.assertNotIn("*physical", clean_m["hwid_map"])
        self.assertNotIn(r"acpi\int3400", clean_m["hwid_map"])
        self.assertNotIn(hw_wwan.lower(), clean_m["hwid_map"])
        self.assertEqual(clean_m["hwid_map"][hw_audio.lower()], base_aud_pid)
        self.assertEqual(clean_m["hwid_map"][hw_wifi.lower()], wifi_pid)
        self.assertEqual(clean_m["dch_hwid_map"][hw_audio.lower()]["realtekext.inf"], ext_aud_pid)
        self.assertNotIn(dell_pid, clean_m["packages"])
        self.assertNotIn(fw_oem_pid, clean_m["packages"])
        self.assertNotIn(fw_ms_pid, clean_m["packages"])


class TestIMP130GetStatsCacheAndNonBlockingStaleFallback(unittest.TestCase):
    """IMP-130: 15.0s TTL keš i neblokirajući lock.acquire(blocking=False) sa stale=True fallback-om."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="wis_v356_imp130_")
        self.pool = DriverPoolManager(pool_dir=os.path.join(self.tmp_dir, "pool"))

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_stats_ttl_15s_and_nonblocking_stale_fallback_when_locked(self):
        self.assertEqual(self.pool._stats_cache_ttl, 15.0)

        # 1. Prvi poziv puni keš i snapshot
        s1 = self.pool.get_stats()
        self.assertEqual(s1["status"], "ok")
        self.assertFalse(s1.get("stale", False))
        self.assertGreater(self.pool._stats_cache_ts, 0.0)
        self.assertIsNotNone(self.pool._stats_last_snapshot)

        # 2. Invalidiraj keš (ili simuliraj istek 15s TTL-a) dok druga nit drži self.lock
        self.pool.invalidate_stats_cache()
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hold_lock():
            with self.pool.lock:
                lock_acquired.set()
                release_lock.wait(timeout=5.0)

        t = threading.Thread(target=_hold_lock, daemon=True)
        t.start()
        self.assertTrue(lock_acquired.wait(timeout=2.0))
        try:
            t0 = time.monotonic()
            stale_stats = self.pool.get_stats()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5, "get_stats() ne sme blokirati dok druga nit drži lock!")
            self.assertTrue(stale_stats.get("stale"), "Očekivan stale=True fallback kada je lock zauzet!")
            self.assertEqual(stale_stats["unique_packages"], s1["unique_packages"])
        finally:
            release_lock.set()
            t.join(timeout=2.0)

        # 3. Posle oslobađanja lock-a, get_stats() ponovo vraća svež rezultat bez stale=True
        s2 = self.pool.get_stats()
        self.assertFalse(s2.get("stale", False))


if __name__ == "__main__":
    unittest.main()
