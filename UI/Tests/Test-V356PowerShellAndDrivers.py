#!/usr/bin/env python3
r"""
Test-V356PowerShellAndDrivers.py
================================
Sveobuhvatna verifikacija WIS v3.5.6 PowerShell 5.1 skripti i modula:
- IMP-134 (Opcija A): 0% Firmware u WUA (P2, P4B, P6, Staged, PostReboot) i DriverStore
- IMP-117: Need-Only -TargetHwids u Invoke-DriverPoolBundleInstall + 0s skip kad je DM cist i GPU ima OEM/WHQL
- IMP-126: Klijentski mikro-bundle (?hwids= + iskljucivo missing_hwids) bez duplog skidanja punog bundle-a
- IMP-122: Asinhroni WUA BeginSearch sa 90s timeoutom i RequestAbort() u P4B
- IMP-119 / IMP-119b: Need-Only WUA HWID filter u P4B + Type='Software' only u P6 kad je DM cist
- IMP-125 / 125b / 125c: Samo brzi Invoke-DeltaDriverHarvest u P6, bez Copy-Item u Models\, ClientToken NAS sync u FirstLogon
- IMP-132: Win 11 24H2 Location ConsentStore cuvanje u wis-location-prev.txt (SetupComplete) i vracanje (Phase6)
- 1:1 paritet, bezbednost i stroga Windows PowerShell 5.1 kompatibilnost.
"""

import hashlib
import pathlib
import re
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
MOD_UPDATE = ROOT / "UI" / "Skripte" / "Modules" / "WIS.Update.psm1"
PHASE6_PS1 = ROOT / "UI" / "Skripte" / "Phases" / "Phase6-Finalize.ps1"

FIRST_LOGON_COPIES = [
    ROOT / "ISO" / "FirstLogon.ps1",
    ROOT / "ISO" / "Skripte" / "FirstLogon.ps1",
    ROOT / "ISO" / "media" / "oem" / "Setup" / "Scripts" / "FirstLogon.ps1",
]
SETUP_COMPLETE_COPIES = [
    ROOT / "ISO" / "SetupComplete.ps1",
    ROOT / "ISO" / "Skripte" / "SetupComplete.ps1",
    ROOT / "ISO" / "media" / "oem" / "Setup" / "Scripts" / "SetupComplete.ps1",
]

OWNED_PS_FILES = [
    MOD_UPDATE,
    PHASE6_PS1,
    FIRST_LOGON_COPIES[0],
    SETUP_COMPLETE_COPIES[0],
]


def _strip_ps_comments(text: str) -> str:
    out = []
    for line in text.splitlines():
        if line.strip().startswith("#"):
            continue
        out.append(line)
    return "\n".join(out)


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestV356PowerShellAndDrivers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upd_src = MOD_UPDATE.read_text(encoding="utf-8-sig")
        cls.p6_src = PHASE6_PS1.read_text(encoding="utf-8-sig")
        cls.fl_src = FIRST_LOGON_COPIES[0].read_text(encoding="utf-8-sig")
        cls.sc_src = SETUP_COMPLETE_COPIES[0].read_text(encoding="utf-8-sig")

    def test_01_ps51_strict_compatibility_bom_and_syntax_tools(self):
        """Svi izmenjeni PS fajlovi cuvaju BOM konvenciju, 0 PS 7+ operatora i prolaze sintaksnu kontrolu."""
        for p in (MOD_UPDATE, PHASE6_PS1, FIRST_LOGON_COPIES[0]):
            self.assertTrue(p.read_bytes().startswith(b"\xef\xbb\xbf"), f"Nedostaje UTF-8 BOM u {p}")

        for p in OWNED_PS_FILES:
            raw = p.read_bytes().decode("utf-8-sig")
            code = _strip_ps_comments(raw)

            # Zabranjeni PS 7+ operatori: ??, ??=, -Parallel, -SkipHttpErrorCheck
            self.assertNotRegex(code, r"\?\?=?|\s-Parallel\b|\s-SkipHttpErrorCheck\b", f"PS 7+ operator u {p.name}")
            # Zabranjen && pipeline chain operator i ternarni ?: van stringova
            for idx, ln in enumerate(code.splitlines(), start=1):
                clean_ln = re.sub(r'"[^"]*"|\'[^\']*\'', '""', ln)
                self.assertNotRegex(
                    clean_ln,
                    r"\)\s*\?\s+[^:]+\s+:\s+",
                    f"Potencijalni PS 7+ ternarni operator na liniji {idx} u {p.name}: {ln}",
                )
                self.assertNotRegex(
                    clean_ln,
                    r"&&",
                    f"Potencijalni PS 7+ && operator na liniji {idx} u {p.name}: {ln}",
                )
            # Zabrana Invoke-Expression / iex
            self.assertNotRegex(code, r"(?i)\bInvoke-Expression\b|\biex\s+", f"Zabranjen Invoke-Expression u {p.name}")

        r1 = subprocess.run([sys.executable, str(ROOT / "ISO" / "Skripte" / "Verify-PowerShellSyntax.py")], capture_output=True, text=True)
        self.assertEqual(r1.returncode, 0, f"Verify-PowerShellSyntax.py pao:\n{r1.stdout}\n{r1.stderr}")

        r2 = subprocess.run([sys.executable, str(ROOT / "ISO" / "Skripte" / "Check-DuplicateHashtableKeys.py")], capture_output=True, text=True)
        self.assertEqual(r2.returncode, 0, f"Check-DuplicateHashtableKeys.py pao:\n{r2.stdout}\n{r2.stderr}")

    def test_02_imp134_option_a_zero_firmware_in_wua_and_driverstore(self):
        """IMP-134 (Opcija A): 0% Firmware u svim WUA pretragama (P2, P4B, P6, Staged, PostReboot) i u Test-WisFirmwareOrCfuInf."""
        # 1. Test-WisFirmwareOrCfuInf blokira Class=Firmware, ClassGuid f2e7dd72-..., UEFI\RES_ i PRSpbDrv
        fw_inf_blk = self.upd_src.split("function Test-WisFirmwareOrCfuInf", 1)[1].split("function Invoke-SafePnpUtilAddDriver", 1)[0]
        self.assertIn(r"Class\s*=\s*Firmware\b", fw_inf_blk)
        self.assertIn("f2e7dd72-6468-4e36-b6f1-6488f42c1b52", fw_inf_blk)
        self.assertIn(r"UEFI\\RES_", fw_inf_blk)
        self.assertIn("PRSpbDrv", fw_inf_blk)

        # 2. Test-WisWuaFirmwareUpdate definisan i eksportovan
        self.assertIn("function Test-WisWuaFirmwareUpdate", self.upd_src)
        fw_wua_blk = self.upd_src.split("function Test-WisWuaFirmwareUpdate", 1)[1].split("function Test-WisWuaDriverMatchesTargetHwids", 1)[0]
        self.assertIn('$drvClass -ieq "Firmware"', fw_wua_blk)
        for token in ("System Firmware", "BIOS", "UEFI", "TPM Firmware", "ME Firmware", "Firmware Update"):
            self.assertIn(token, fw_wua_blk, f"Nedostaje '{token}' u Test-WisWuaFirmwareUpdate")
        self.assertIn("Description", fw_wua_blk)
        self.assertIn("BundledUpdates", fw_wua_blk)

        # Proveri regex tacnost nad pozitivnim (Firmware) i negativnim (Net/Bluetooth/MEDIA/System) naslovima
        m_rx = re.search(r"\$fwTextRx\s*=\s*'([^']+)'", fw_wua_blk)
        self.assertIsNotNone(m_rx, "Nedostaje $fwTextRx u Test-WisWuaFirmwareUpdate")
        fw_rx = re.compile(m_rx.group(1), re.IGNORECASE)
        for blocked_title in (
            "Dell Inc. - Firmware - 1.24.0",
            "HP Inc. - System Firmware - 01.18.00",
            "Lenovo Ltd. - BIOS Update Utility 1.42",
            "Surface UEFI - 18.200.143.0",
            "Intel - TPM Firmware 2.0",
            "Intel - ME Firmware Update 16.1.30",
            "Firmware Update for ThinkPad T14",
        ):
            if " - Firmware - " in blocked_title:
                # Taj slucaj hvata DriverClass -ieq 'Firmware'
                continue
            self.assertRegex(blocked_title, fw_rx, f"Regex nije uhvatio firmware naslov: {blocked_title}")

        for safe_title in (
            "Intel Corporation - Net - 23.80.0.7",
            "Realtek Semiconductor Corp. - Bluetooth - 1.10.1060.3001",
            "Realtek Semiconductor Corp. - MEDIA - 6.0.9600.1",
            "Intel - System - 10.1.45.9",
            "Intel(R) Smart Sound Technology (Intel(R) SST) Audio Controller",
            "NVIDIA - Display - 32.0.15.6636",
        ):
            self.assertNotRegex(safe_title, fw_rx, f"Normalan drajver ne sme biti blokiran kao Firmware: {safe_title}")

        # 3. Primenjen u SVIM WUA tokovima (P2, BgWU, P6, P4B, Staged, PostReboot)
        wu_phase_blk = self.upd_src.split("function Invoke-WindowsUpdatePhase", 1)[1].split("function Invoke-Phase2Drivers", 1)[0]
        p2_blk = self.upd_src.split("function Invoke-Phase2Drivers", 1)[1].split("function Write-BackgroundWuStatus", 1)[0]
        bg_wu_blk = self.upd_src.split("function Invoke-BackgroundWindowsUpdateWorker", 1)[1].split("function Invoke-WindowsUpdateSecondPass", 1)[0]
        p6_wu_blk = self.upd_src.split("function Invoke-WindowsUpdateSecondPass", 1)[1].split("function Wait-WindowsUpdateCompletionBarrier", 1)[0]
        p4b_blk = self.upd_src.split("function Invoke-BackgroundDriverDownloadWorker", 1)[1].split("function Start-BackgroundDriverDownloadWorker", 1)[0]
        staged_blk = self.upd_src.split("function Invoke-StagedDriverInstall", 1)[1].split("function Invoke-PostRebootDriverFinalize", 1)[0]
        post_blk = self.upd_src.split("function Invoke-PostRebootDriverFinalize", 1)[1].split("function Invoke-DeltaDriverHarvest", 1)[0]

        for name, blk in (
            ("Invoke-WindowsUpdatePhase", wu_phase_blk),
            ("Invoke-Phase2Drivers", p2_blk),
            ("Invoke-BackgroundWindowsUpdateWorker", bg_wu_blk),
            ("Invoke-WindowsUpdateSecondPass", p6_wu_blk),
            ("Invoke-BackgroundDriverDownloadWorker", p4b_blk),
            ("Invoke-StagedDriverInstall", staged_blk),
            ("Invoke-PostRebootDriverFinalize", post_blk),
        ):
            self.assertIn("Test-WisWuaFirmwareUpdate", blk, f"Nedostaje Test-WisWuaFirmwareUpdate blokada u {name}")

        # U P6 Start-Job-u sacuvani DriverClass i Description i dodat inline Firmware guard
        self.assertIn("DriverClass = $uDrvClass", p6_wu_blk)
        self.assertIn("Description = $uDesc", p6_wu_blk)
        self.assertIn('$upCls -ieq "Firmware"', p6_wu_blk)

        export_blk = self.upd_src.split("Export-ModuleMember", 1)[1]
        self.assertIn("Test-WisWuaFirmwareUpdate", export_blk)

    def test_03_imp117_and_imp126_need_only_target_hwids_and_micro_bundle(self):
        """IMP-117 + IMP-126: Need-Only -TargetHwids u Invoke-DriverPoolBundleInstall, 0s skip, ?hwids= mikro-bundle i zastita od duplog skidanja."""
        need_blk = self.upd_src.split("function Get-WisDevicesNeedingOemDrivers", 1)[1].split("function Invoke-WisEarlyOemPrefetch", 1)[0]
        self.assertIn('basicdisplay.inf', need_blk)

        pool_blk = self.upd_src.split("function Invoke-DriverPoolBundleInstall", 1)[1].split("function Invoke-ModelDriversPreInstall", 1)[0]
        self.assertIn("Get-WisDevicesNeedingOemDrivers", pool_blk)
        self.assertIn("Get-WisProblematicDevicesForStaging", pool_blk)
        self.assertIn("$needOnlyHwids = @($needOnlySet)", pool_blk)
        self.assertIn("if ($needOnlyHwids.Count -eq 0)", pool_blk)
        self.assertIn("preskacem preuzimanje i pnputil petlju za 0s", pool_blk)
        self.assertIn(
            'Install-DriverTarArchive -TarPath $localTar -CleanModel $safeLbl -ExtractRoot $localTemp -SourceLabel "ServiceHub Driver Pool" -TargetHwids $needOnlyHwids',
            pool_blk,
        )

        # IMP-126: Ciljani -MissingHwids salje samo missing_hwids (prazan $allItems), ?hwids= query i bez duplog skidanja punog bundle-a
        self.assertIn("$isTargetedMicroBundle = ($missItems.Count -gt 0)", pool_blk)
        self.assertIn("$allItems = @()", pool_blk)
        self.assertIn("?hwids=$hwidsQueryVal", pool_blk)
        self.assertIn("WisDriverPoolFullDownloadedModels", pool_blk)

    def test_04_imp122_p4b_async_wua_begin_search_with_90s_timeout(self):
        """IMP-122: P4B koristi asinhroni BeginSearch + 500ms polling + 90s timeout + RequestAbort() i status SEARCHING."""
        p4b_blk = self.upd_src.split("function Invoke-BackgroundDriverDownloadWorker", 1)[1].split("function Start-BackgroundDriverDownloadWorker", 1)[0]

        self.assertIn(
            'Write-DriverStageStatus -State "SEARCHING" -HubStagedCount $hubStagedCount -WuDownloadedCount $wuDownloadedCount -TotalCount $hubStagedCount -CurrentItem "Pretraga Windows Update kataloga drajvera (max 90s)..." -LocalSetupDir $LocalSetupDir',
            p4b_blk,
        )
        self.assertNotIn('$wuSearcher.Search("IsInstalled=0 and Type=\'Driver\'")', p4b_blk)
        self.assertIn('$searchJob = $wuSearcher.BeginSearch("IsInstalled=0 and Type=\'Driver\'", $null, $null)', p4b_blk)
        self.assertIn("$wuaSearchTimeoutSec = 90", p4b_blk)
        self.assertIn("while (-not $searchJob.IsCompleted)", p4b_blk)
        self.assertIn("Start-Sleep -Milliseconds 500", p4b_blk)
        self.assertIn("$searchJob.RequestAbort()", p4b_blk)
        self.assertIn('-Level "WARN"', p4b_blk)
        self.assertIn("$searchResult = $wuSearcher.EndSearch($searchJob)", p4b_blk)

    def test_05_imp119_and_imp119b_need_only_wua_and_p6_software_only(self):
        """IMP-119 + IMP-119b: P4B odbacuje WUA drajvere van needOnlyHwids; P6 trazi samo Type='Software' kad je DM cist."""
        # IMP-119: Test-WisWuaDriverMatchesTargetHwids definisan, eksportovan i koriscen u P4B
        self.assertIn("function Test-WisWuaDriverMatchesTargetHwids", self.upd_src)
        match_blk = self.upd_src.split("function Test-WisWuaDriverMatchesTargetHwids", 1)[1].split("function Restore-WisLocationConsentFromMarker", 1)[0]
        self.assertIn("DriverHardwareID", match_blk)
        self.assertIn("&SUBSYS_[0-9A-F]{8}", match_blk)

        p4b_blk = self.upd_src.split("function Invoke-BackgroundDriverDownloadWorker", 1)[1].split("function Start-BackgroundDriverDownloadWorker", 1)[0]
        self.assertIn("Get-WisDevicesNeedingOemDrivers", p4b_blk)
        self.assertIn("Test-WisWuaDriverMatchesTargetHwids -UpdateItem $u -TargetHwids $needOnlyHwids", p4b_blk)

        export_blk = self.upd_src.split("Export-ModuleMember", 1)[1]
        self.assertIn("Test-WisWuaDriverMatchesTargetHwids", export_blk)

        # IMP-119b: P6 Invoke-WindowsUpdateSecondPass kad je DM cist -> iskljucivo Type='Software'
        p6_wu_blk = self.upd_src.split("function Invoke-WindowsUpdateSecondPass", 1)[1].split("function Wait-WindowsUpdateCompletionBarrier", 1)[0]
        self.assertIn("Test-WisDeviceManagerClean", p6_wu_blk)
        self.assertIn("\"IsInstalled=0 and Type='Software'\"", p6_wu_blk)
        self.assertIn("$searcher.Search($effCriteria)", p6_wu_blk)
        self.assertIn("if ($dmCleanP6 -and ($u.Type -eq 2 -or $isDrv))", p6_wu_blk)

    def test_06_imp125_125b_125c_delta_harvest_only_no_models_copy_and_client_token_sync(self):
        """IMP-125/125b/125c: Phase6 samo Invoke-DeltaDriverHarvest; bez Copy-Item u Models\\; FirstLogon sinhronizuje ClientToken bez logovanja."""
        # IMP-125: Phase6-Finalize.ps1 bez Export-ServisHardwareDrivers fallbacka
        self.assertIn("Invoke-DeltaDriverHarvest -LocalSetupDir $LocalSetupDir", self.p6_src)
        self.assertNotIn("Export-ServisHardwareDrivers", self.p6_src)
        self.assertIn("[IMP-125]", self.p6_src)

        # IMP-125b: WIS.Update.psm1 bez tihog Copy-Item -Recurse u Models\ kada SMB/tar pukne
        exp_blk = self.upd_src.split("function Export-ServisHardwareDrivers", 1)[1].split("function Export-ServisNetworkDrivers", 1)[0]
        self.assertNotIn('Copy-Item -Path "$srcFolder\\*" -Destination $destFolder -Recurse', exp_blk)
        self.assertIn("[IMP-125b]", exp_blk)

        # IMP-125c: FirstLogon.ps1 sinhronizuje [ServisHub] ClientToken sa NAS Wifi-Servis.ini bez logovanja tajne
        self.assertIn("[IMP-125c]", self.fl_src)
        self.assertIn("ClientToken", self.fl_src)
        self.assertIn("[ServisHub]", self.fl_src)
        self.assertIn("Wifi-Servis.ini", self.fl_src)
        # Ispravna Windows net.exe use sintaksa (lozinka pre /user:) + fallback sa host\user + cleanup svih mapiranih UNC-ova
        self.assertIn('& net.exe use $uncRootTok $nasPassTok "/user:$nasUserTok" /persistent:no', self.fl_src)
        self.assertIn('& net.exe use $uncRootTok $nasPassTok "/user:$nasHostTok\\$nasUserTok" /persistent:no', self.fl_src)
        self.assertIn("mappedUncsForTok", self.fl_src)
        self.assertIn("foreach ($mUnc in $mappedUncsForTok)", self.fl_src)
        # Write-Log sanitizuje ClientToken i Password
        wl_blk = self.fl_src.split("function Write-Log", 1)[1].split("# Inicijalizacija initial_start_time", 1)[0]
        self.assertIn("ClientToken", wl_blk)
        self.assertIn("***MASKIRANO***", wl_blk)

        # Nijedna Write-Log linija ne sme stampati promenljive sa tajnama
        for idx, ln in enumerate(self.fl_src.splitlines(), start=1):
            if "Write-Log" in ln:
                for sec_var in ("$nasTokenFound", "$nasPassTok", "$candTok", "$tokVal"):
                    self.assertNotIn(sec_var, ln, f"Curenje tajne {sec_var} u FirstLogon.ps1:{idx}")

    def test_07_imp132_win11_24h2_location_consent_save_and_restore(self):
        """IMP-132: SetupComplete cuva prethodnu Location vrednost u wis-location-prev.txt; Phase6 + WIS.Update je vracaju."""
        # SetupComplete.ps1: cuva prethodnu vrednost pre postavljanja Value=Allow
        idx_save = self.sc_src.find("wis-location-prev.txt")
        idx_allow = self.sc_src.find("& reg.exe add \"HKLM\\$locSubKey\" /v 'Value' /t REG_SZ /d 'Allow'")
        self.assertGreater(idx_save, 0, "SetupComplete.ps1 mora cuvati prethodnu Location vrednost u wis-location-prev.txt")
        self.assertGreater(idx_allow, idx_save, "Cuvanje wis-location-prev.txt mora biti PRE postavljanja Value=Allow")
        self.assertIn("ConsentStore\\location", self.sc_src)
        self.assertIn("$prevLocConsentVal = 'Deny'", self.sc_src)

        # Phase6-Finalize.ps1: u finally bloku proverava wis-location-prev.txt i poziva Restore-WisLocationConsentFromMarker
        idx_finally = self.p6_src.find("} finally {")
        self.assertGreater(idx_finally, 0)
        after_finally = self.p6_src[idx_finally:]
        self.assertIn("wis-location-prev.txt", after_finally)
        self.assertIn("Restore-WisLocationConsentFromMarker -LocalSetupDir $LocalSetupDir", after_finally)

        # WIS.Update.psm1: Restore-WisLocationConsentFromMarker definisan i eksportovan
        self.assertIn("function Restore-WisLocationConsentFromMarker", self.upd_src)
        rest_blk = self.upd_src.split("function Restore-WisLocationConsentFromMarker", 1)[1].split("function Start-AppWorker", 1)[0]
        self.assertIn("wis-location-prev.txt", rest_blk)
        self.assertIn(r"HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\location", rest_blk)
        self.assertIn("NonPackaged", rest_blk)
        self.assertIn('$restoreVal = "Deny"', rest_blk)
        self.assertIn("Remove-Item -LiteralPath $mp -Force", rest_blk)

        export_blk = self.upd_src.split("Export-ModuleMember", 1)[1]
        self.assertIn("Restore-WisLocationConsentFromMarker", export_blk)

    def test_08_iso_1to1_sha256_parity_and_no_secret_leaks(self):
        """1:1 SHA-256 paritet svih kopija FirstLogon.ps1, SetupComplete.ps1 i opcionalnih $OEM$ kopija + bez curenja tajni."""
        fl_hash = _sha256(FIRST_LOGON_COPIES[0])
        for cp in FIRST_LOGON_COPIES[1:]:
            self.assertEqual(fl_hash, _sha256(cp), f"Narusan 1:1 SHA-256 paritet za {cp}")

        sc_hash = _sha256(SETUP_COMPLETE_COPIES[0])
        for cp in SETUP_COMPLETE_COPIES[1:]:
            self.assertEqual(sc_hash, _sha256(cp), f"Narusan 1:1 SHA-256 paritet za {cp}")

        # Ako postoji ISO/sources/$OEM$/$1/setup na disku, proveri i tamo 1:1 paritet
        iso_oem_setup = ROOT / "ISO" / "sources" / "$OEM$" / "$1" / "setup"
        optional_pairs = [
            (MOD_UPDATE, iso_oem_setup / "Skripte" / "Modules" / "WIS.Update.psm1"),
            (PHASE6_PS1, iso_oem_setup / "Skripte" / "Phases" / "Phase6-Finalize.ps1"),
            (FIRST_LOGON_COPIES[0], iso_oem_setup / "FirstLogon.ps1"),
            (SETUP_COMPLETE_COPIES[0], iso_oem_setup / "SetupComplete.ps1"),
        ]
        for src_p, dst_p in optional_pairs:
            if dst_p.is_file():
                self.assertEqual(_sha256(src_p), _sha256(dst_p), f"Narusan 1:1 OEM paritet za {dst_p}")

        # Nijedna log linija u WIS.Update.psm1 ni Phase6-Finalize.ps1 ne sme ispisivati token/lozinku
        for name, src in (("WIS.Update.psm1", self.upd_src), ("Phase6-Finalize.ps1", self.p6_src)):
            for idx, ln in enumerate(src.splitlines(), start=1):
                if "Write-ServisLog" in ln or "Send-IpcLog" in ln:
                    for sec_var in ("$uPass", "$nasPass", "$clientTok", "$poolClientTok", "$clientTokClean"):
                        self.assertNotIn(sec_var, ln, f"Curenje tajne {sec_var} u {name}:{idx}")


if __name__ == "__main__":
    unittest.main()
