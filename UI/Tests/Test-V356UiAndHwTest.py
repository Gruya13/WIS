#!/usr/bin/env python3
"""
Test-V356UiAndHwTest.py
=======================
Ugovorni i Mono C# 5 runtime testovi za WIS v3.5.6 UI i HwTest izmene:
- IMP-137 (Dodatne periferije: autoritativni verdicti, IR WMI + HardwareProbe.IsIrCameraEntry, touchscreen refresh, hw JSON)
- IMP-127 / IMP-127b (PreAutoDriverGate: ignore UEFI/SWC/Firmware/SoftwareComponent, companion HID/HSA, CanEmergencyUnlock kod >=2 restarta)
- IMP-126 / IMP-126b (pnputil /restart-device za Code 10/31/43, p5-gpu-settle-reboot.flag max 1x, auto_gate_unresolved_device_errors)
- IMP-121 / IMP-129 (8s PL2 grace za SVE CPU familije na WMI_ACPI bez throttling-a + idle >=95C static guard + ciscenje thermal_critical na Pass)
- IMP-115 (phase6_final handover_ready i status NEEDS_ATTENTION)
- IMP-132 (Win11 24H2 privremeni HKLM ConsentStore\\location = Allow sa try/finally vracanjem)
- IMP-124 (KeyboardTestWindow: provera i vracanje Wi-Fi radija preko WlanSetInterface pri zatvaranju)
- IMP-133 (Autopilot ZTD retry: do 2 pokusaja 5s/10s za UNVERIFIED_NO_ZTD_RESPONSE kad postoji mreza)
- IMP-128 (Kanonski SR/EN u JSON kartonu bez CJK karaktera, dok UI zadrzava SR/ZH)
- IMP-118 / IMP-120 / IMP-123 (BatteryBar PENDING na laptopu u P2/P3, License ne ostaje RUNNING, filtriranje 127.0.0.1)
"""

import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
UI_DIR = ROOT / "UI"
HWTEST_DIR = UI_DIR / "HwTest"


class TestV356UiAndHwTestContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.models_cs = (UI_DIR / "Models.cs").read_text(encoding="utf-8")
        cls.mw_cs = (UI_DIR / "MainWindow.xaml.cs").read_text(encoding="utf-8")
        cls.mw_hw_cs = (UI_DIR / "MainWindow.Hardware.cs").read_text(encoding="utf-8")
        cls.mw_hwt_cs = (UI_DIR / "MainWindow.HwTest.cs").read_text(encoding="utf-8")
        cls.tel_cs = (UI_DIR / "TelemetryService.cs").read_text(encoding="utf-8")
        cls.gate_cs = (HWTEST_DIR / "Core" / "DriverReadinessGate.cs").read_text(encoding="utf-8")
        cls.diag_cs = (HWTEST_DIR / "Core" / "AutoHardwareDiagnostics.cs").read_text(encoding="utf-8")
        cls.loc_cs = (HWTEST_DIR / "Core" / "HwTestLocalization.cs").read_text(encoding="utf-8")
        cls.native_cs = (HWTEST_DIR / "Interop" / "NativeMethods.cs").read_text(encoding="utf-8")
        cls.shell_cs = (HWTEST_DIR / "HwTestShell.cs").read_text(encoding="utf-8")
        cls.kbd_cs = (HWTEST_DIR / "Tests" / "KeyboardTestWindow.cs").read_text(encoding="utf-8")

    def test_01_imp137_authoritative_peripherals_ir_wmi_touchscreen_and_telemetry(self):
        # 1a. Models.cs autoritativni flagovi i Apply*Verdict metode sa RebuildOverviewPeripherals(true)
        for tok in (
            "HasAuthoritativeIrCameraVerdict",
            "HasAuthoritativeFingerprintVerdict",
            "HasAuthoritativeTouchscreenVerdict",
            "public void ApplyIrCameraVerdict(bool hasIr, string nameOrStatus)",
            "public void ApplyFingerprintVerdict(bool hasFp, string nameOrStatus)",
            "public void ApplyTouchscreenVerdict(bool hasTouch, string status)",
        ):
            self.assertIn(tok, self.models_cs)

        for method_name in ("ApplyIrCameraVerdict", "ApplyFingerprintVerdict", "ApplyTouchscreenVerdict"):
            blk = self.models_cs.split(f"public void {method_name}(", 1)[1][:2500]
            self.assertIn("RebuildOverviewPeripherals(true);", blk)

        # 1b. MainWindow.HwTest.cs: SyncPeripheralsFromHwTestRunResult pozvan u OnEmbeddedHwTestReportSaved
        self.assertIn("SyncPeripheralsFromHwTestRunResult(runResult);", self.mw_hwt_cs)
        sync_blk = self.mw_hwt_cs.split("private void SyncPeripheralsFromHwTestRunResult(", 1)[1].split("private void OnEmbeddedHwTestReportSaved(", 1)[0]
        for tok in (
            '"ir_camera"',
            '"ir_passed"',
            '"ir_camera_name"',
            "ApplyIrCameraVerdict(true",
            '"fingerprint"',
            "ApplyFingerprintVerdict(true",
            '"touchscreen"',
            "ApplyTouchscreenVerdict(true",
            "RebuildOverviewPeripherals(true);",
        ):
            self.assertIn(tok, sync_blk)

        # 1c. MainWindow.Hardware.cs: siri WMI upit + HardwareProbe.IsIrCameraEntry + autoritativni guard + touchscreen refresh
        self.assertNotIn("Name LIKE '%IR%'", self.mw_hw_cs)
        self.assertIn("PNPClass = 'Camera' OR PNPClass = 'Image' OR PNPClass = 'Sensor' OR PNPClass = 'Biometric'", self.mw_hw_cs)
        self.assertIn("WIS.HwTest.Core.HardwareProbe.IsIrCameraEntry(name, desc, devId)", self.mw_hw_cs)
        for tok in (
            'SWC\\\\',
            'ROOT\\\\',
            "MS_FACE_AUTH",
            "Virtual",
            "Software",
            "HasAuthoritativeIrCameraVerdict",
            "HasAuthoritativeFingerprintVerdict",
            "HasAuthoritativeTouchscreenVerdict",
            "RefreshTouchscreenStatus();",
        ):
            self.assertIn(tok, self.mw_hw_cs)

        # 1d. TelemetryService.cs: periferije u hw objektu
        for key in ('"ir_camera"', '"fingerprint"', '"touchscreen"', '"wwan"', '"esim"', '"smart_card"', '"nfc"'):
            self.assertIn(key, self.tel_cs)

    def test_02_imp127_127b_preauto_driver_gate_ignore_companion_and_emergency_unlock(self):
        # IMP-127: IsIgnoredPnpDevice + IsNonEssentialCompanionDevice
        ign_blk = self.gate_cs.split("public static bool IsIgnoredPnpDevice(", 1)[1].split("public static bool IsNonEssentialCompanionDevice(", 1)[0]
        for tok in ('"UEFI\\\\"', '"SWC\\\\"', '"Firmware"', '"SoftwareComponent"'):
            self.assertIn(tok, ign_blk)

        self.assertIn("public static bool IsNonEssentialCompanionDevice(string name, string deviceId, string pnpClass)", self.gate_cs)
        self.assertIn("HID CLASS SETTINGS DRIVER", self.gate_cs)
        self.assertIn("HSA DEVICE", self.gate_cs)
        self.assertIn("PNPClass = 'HIDClass' OR PNPClass = 'Mouse'", self.gate_cs)

        # IMP-127b: driver_gate_reboots >= 2 i !IsDriverInstallActive -> CanEmergencyUnlock = true
        self.assertIn("ReadDriverGateRebootCount()", self.gate_cs)
        self.assertIn("state.CanEmergencyUnlock = (!state.IsDriverInstallActive && gateReboots >= 2);", self.gate_cs)
        self.assertIn("state.CanEmergencyUnlock = (!state.IsDriverInstallActive && gateReboots >= 2);", self.mw_hwt_cs)
        self.assertIn("CanEmergencyUnlock=true", self.mw_cs)
        self.assertIn("DriverReadinessGate.ReadDriverGateRebootCount() >= 2", self.shell_cs)

    def test_03_imp126_126b_pnputil_code10_31_43_and_gpu_settle_reboot_passthrough(self):
        for tok in (
            "ConfigManagerErrorCode = 10 OR ConfigManagerErrorCode = 31 OR ConfigManagerErrorCode = 43",
            "HasRecoverablePnpErrorDevice(",
            "HasDisplayCode43Error(",
            "p5-gpu-settle-reboot.flag",
            "auto_gate_unresolved_device_errors",
            "PersistAutoGateUnresolvedErrorsToDeployState(",
        ):
            self.assertIn(tok, self.shell_cs)

    def test_04_imp121_129_cpu_8s_pl2_grace_all_families_and_clear_thermal_critical(self):
        # IMP-121: 8s PL2 grace na WMI_ACPI za SVE CPU familije (bez ogranicenja na Core Ultra) + idle >= 95C static guard
        cpu_blk = self.diag_cs.split("public TestItemResult RunCpuStress(", 1)[1]
        for tok in (
            "const double pl2GraceSeconds = 8.0;",
            "idleStaticAcpiHigh",
            "inWmiAcpiPl2Grace",
            '"WMI_ACPI_STATIC"',
            '"throttling_detected"',
            '"pl2_grace_sec"',
            '"pl2_grace_applied"',
        ):
            self.assertIn(tok, cpu_blk)
        self.assertNotIn("CORE ULTRA", cpu_blk.upper(), "PL2 grace ne sme biti ograničen samo na Core Ultra")

        # IMP-129: TryRestorePersistedTestState cisti stari thermal_critical kad auto_cpu ima Status == Pass
        restore_blk = self.shell_cs.split("public bool TryRestorePersistedTestState()", 1)[1].split("private static bool TryParseCheckpointStatus(", 1)[0]
        self.assertIn("parsedStatus == TestStatus.Pass", restore_blk)
        self.assertIn("_phase5ThermalCritical = false;", restore_blk)
        self.assertIn("restoredCpuItem.Status == TestStatus.Pass", restore_blk)

    def test_05_imp115_phase6_final_handover_ready_and_needs_attention(self):
        self.assertIn("public static bool ComputePhase6HandoverReady(", self.tel_cs)
        p6_blk = self.tel_cs.split("public void ReuploadUpdatedReportAfterHwTestAsync(", 1)[1]
        self.assertNotIn('reportPayload["handover_ready"] = true;', p6_blk)
        self.assertNotIn('reportPayload["status"] = "COMPLETED";', p6_blk)
        self.assertIn("ComputePhase6HandoverReady(", p6_blk)
        for tok in ('"IMA_AUTOPILOT"', '"NIJE_PROVERENO"', '"THERMAL_CRITICAL"', '"NEEDS_ATTENTION"'):
            self.assertIn(tok, self.tel_cs)

    def test_06_imp132_win11_24h2_temp_location_consent_with_try_finally(self):
        for tok in (
            "TryTemporarilyAllowLocationConsent()",
            "RestoreLocationConsent(",
            r'SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\location',
            '"Allow"',
        ):
            self.assertIn(tok, self.native_cs)

        scan_blk = self.diag_cs.split("if (!hwRadioOff && !swRadioOff)", 1)[1][:2200]
        self.assertIn("TryTemporarilyAllowLocationConsent()", scan_blk)
        self.assertIn("finally", scan_blk)
        self.assertIn("RestoreLocationConsent(locConsentBackup);", scan_blk)

    def test_07_imp124_keyboard_test_wifi_radio_restore(self):
        self.assertIn("WlanSetInterface(", self.native_cs)
        self.assertIn("public static bool EnableWifiSoftwareRadio()", self.native_cs)
        self.assertIn("QueryWifiRadioState(out _initialWifiRadioQueried, out _initialWifiHwRadioOff, out _initialWifiSwRadioOff);", self.kbd_cs)
        self.assertIn("RestoreWifiRadioIfDisabledDuringTest();", self.kbd_cs)
        self.assertIn("NativeMethods.EnableWifiSoftwareRadio()", self.kbd_cs)

    def test_08_imp133_autopilot_ztd_retry_5s_10s(self):
        for tok in (
            "IsZtdUnverifiedNoResponse(",
            "UNVERIFIED_NO_ZTD_RESPONSE",
            "HasActiveNetworkForAutopilotRetry()",
            "int[] ztdRetryDelaysMs = new int[] { 5000, 10000 };",
        ):
            self.assertIn(tok, self.mw_cs)

    def test_09_imp128_canonical_sr_en_json_no_cjk(self):
        self.assertIn("public static bool ContainsCjk(string text)", self.loc_cs)
        self.assertIn("public static string ToCanonicalSerbian(string text)", self.loc_cs)
        self.assertIn("HwTestLocalization.ToCanonicalSerbian(", self.shell_cs)
        self.assertIn("CanonicalizeTelemetryText(", self.tel_cs)
        self.assertIn("CanonicalizeReportPayloadTextFields(", self.tel_cs)

    def test_10_imp118_120_123_batterybar_pending_license_and_loopback_ip(self):
        # IMP-118: BatteryBar PENDING na laptopu u P2/P3
        self.assertIn('Status = "PENDING"', self.models_cs)
        self.assertIn('UpdateAppStatus("BatteryBar", "PENDING"', self.models_cs)
        self.assertIn('hydrated["BatteryBar"] = "PENDING";', self.mw_cs)

        # IMP-120: License ne ostaje RUNNING u P4/P5/P6 kartonu
        self.assertIn('hydrated["License"] == "RUNNING"', self.mw_cs)
        self.assertIn("NormalizeFinalizedLicenseAppStatus(", self.tel_cs)
        self.assertIn("ResolveLicenseAppStatusFromDisk()", self.tel_cs)

        # IMP-123: Filtriranje 127.0.0.1 u TelemetryService.cs
        self.assertIn("public static string SanitizeTelemetryIpAddress(string rawIp)", self.tel_cs)
        self.assertIn('{ "ip", SanitizeTelemetryIpAddress(_viewModel.IpAddress) }', self.tel_cs)

    def test_11_csharp5_syntax_guard_on_modified_files(self):
        """Proverava C# 5.0 kompatibilnost svih 11 izmenjenih fajlova preko mcs -langversion:5 --parse."""
        modified_files = [
            UI_DIR / "Models.cs",
            UI_DIR / "MainWindow.xaml.cs",
            UI_DIR / "MainWindow.Hardware.cs",
            UI_DIR / "MainWindow.HwTest.cs",
            UI_DIR / "TelemetryService.cs",
            HWTEST_DIR / "Core" / "DriverReadinessGate.cs",
            HWTEST_DIR / "Core" / "AutoHardwareDiagnostics.cs",
            HWTEST_DIR / "Core" / "HwTestLocalization.cs",
            HWTEST_DIR / "Interop" / "NativeMethods.cs",
            HWTEST_DIR / "HwTestShell.cs",
            HWTEST_DIR / "Tests" / "KeyboardTestWindow.cs",
        ]
        mcs = shutil.which("mcs")
        if mcs:
            cmd = [mcs, "-langversion:5", "--parse"] + [str(p) for p in modified_files]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(
                res.returncode,
                0,
                f"mcs -langversion:5 --parse nije uspeo:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
            )


class TestV356RuntimeMonoBehavior(unittest.TestCase):
    """Kompajlira i izvršava stvarne C# module sa mcs -langversion:5 u Mono-u."""

    def test_runtime_v356_gate_localization_telemetry_handover_ip_and_hw(self):
        mcs = shutil.which("mcs")
        mono = shutil.which("mono")
        if not mcs or not mono:
            self.skipTest("mcs ili mono nije dostupan u okruženju")

        with tempfile.TemporaryDirectory(prefix="wis-v356-ui-tests-") as tmp_str:
            tmp = pathlib.Path(tmp_str)
            stub_cs = tmp / "Stubs.cs"
            stub_cs.write_text(
                """
using System;
using System.Collections.Generic;
using System.Windows.Threading;

namespace System.Windows
{
    public class Application
    {
        public static Application Current { get { return null; } }
        public Dispatcher Dispatcher { get { return null; } }
    }
}

namespace WIS.UI
{
    public class BenchmarkBaseline
    {
        public double FleetP50TotalSeconds { get; set; }
        public Dictionary<int, double> PhaseAveragesSeconds { get; set; }
        public Dictionary<string, double> ModelAveragesSeconds { get; set; }
        public string SourceLabel { get; set; }
        public BenchmarkBaseline()
        {
            PhaseAveragesSeconds = new Dictionary<int, double>();
            ModelAveragesSeconds = new Dictionary<string, double>();
        }
    }

    public class HardwareInfoViewModel
    {
        public string SerialNumber { get; set; }
        public string MotherboardModel { get; set; }
        public string OverviewResolution { get; set; }
        public bool HasIrCamera { get; set; }
        public bool HasFingerprint { get; set; }
        public bool HasTouchscreen { get; set; }
        public bool HasWwan { get; set; }
        public bool HasEsim { get; set; }
        public bool HasSmartCard { get; set; }
        public bool HasNfc { get; set; }
    }

    public class AutopilotViewModel
    {
        public string MatrixCode { get; set; }
        public string StatusLevel { get; set; }
        public bool IsLocked { get; set; }
        public bool IsRegistered { get; set; }
        public bool ConfirmedFree { get; set; }
        public string TenantDomain { get; set; }
        public string ProfileTenantDomain { get; set; }
        public string TenantId { get; set; }
        public string ProfileTenantId { get; set; }
        public string AssignedDeviceName { get; set; }
        public string QueryMode { get; set; }
        public bool HasLocalTraces { get; set; }
        public string Source { get; set; }
        public string HwManufacturer { get; set; }
        public string HwModel { get; set; }
        public string HwSerialNumber { get; set; }

        public static string ComputeBinaryVerdict(string matrixCode, bool isLocked, bool isRegistered, bool confirmedFree)
        {
            string code = string.IsNullOrWhiteSpace(matrixCode) ? "" : matrixCode.Trim().ToUpperInvariant();
            if (isLocked || isRegistered || code == "LOCKED_TENANT" || code == "HIDDEN_LOCK")
                return "IMA_AUTOPILOT";
            if (confirmedFree && (code == "CONFIRMED_CLEAN" || code == "CLEAN" || code == "RELEASED_LOCAL_TRACES" || string.IsNullOrEmpty(code)))
                return "NEMA_AUTOPILOT";
            return "NIJE_PROVERENO";
        }
    }

    public class MainViewModel
    {
        public string ComputerModel { get; set; }
        public string SerialNumber { get; set; }
        public string CpuInfo { get; set; }
        public string RamInfo { get; set; }
        public string DiskInfo { get; set; }
        public string BatteryStatus { get; set; }
        public bool IsLaptop { get; set; }
        public int CurrentPhase { get; set; }
        public string PhaseName { get; set; }
        public string LiveStatus { get; set; }
        public int Progress { get; set; }
        public string WifiSsid { get; set; }
        public string IpAddress { get; set; }
        public string ConnectionType { get; set; }
        public string NasLatency { get; set; }
        public string NasStatus { get; set; }
        public string DownloadedMb { get; set; }
        public bool IsLanConnected { get; set; }
        public bool IsWifiConnected { get; set; }
        public long LanLinkSpeedMbps { get; set; }
        public string LanAdapterName { get; set; }
        public string LanMacAddress { get; set; }
        public int DiskWear { get; set; }
        public string SmartStatus { get; set; }
        public int BatteryHealth { get; set; }
        public string CpuUsage { get; set; }
        public string RamUsage { get; set; }
        public bool CriticalStressFailure { get; set; }
        public HardwareInfoViewModel HardwareInfo { get; set; }
        public AutopilotViewModel Autopilot { get; set; }
        public Dictionary<string, string> AppsSnapshot { get; set; }

        public MainViewModel()
        {
            HardwareInfo = new HardwareInfoViewModel();
            Autopilot = new AutopilotViewModel();
            AppsSnapshot = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        }

        public Dictionary<string, string> GetAppsStatusSnapshot()
        {
            return new Dictionary<string, string>(AppsSnapshot, StringComparer.OrdinalIgnoreCase);
        }

        public void AddLog(string level, string tag, string message) { }
        public void UpdateServiceHubConnection(string url, string version, bool connected, string publicUrl = null, string channel = null) { }
        public void ApplyBenchmarkBaseline(BenchmarkBaseline baseline) { }
        public void ApplyFleetBenchmarkBaseline(BenchmarkBaseline baseline) { }
    }
}
""",
                encoding="utf-8",
            )

            runner_cs = tmp / "Runner.cs"
            runner_cs.write_text(
                """
using System;
using System.Collections.Generic;
using System.Reflection;
using WIS.HwTest.Core;
using WIS.UI;

public static class Runner
{
    private static void Assert(bool cond, string msg)
    {
        if (!cond) throw new Exception("ASSERT FAILED: " + msg);
    }

    public static int Main()
    {
        // 1. IMP-127: IsIgnoredPnpDevice & IsNonEssentialCompanionDevice
        Assert(DriverReadinessGate.IsIgnoredPnpDevice(@"UEFI\\RES_{1234}\\0", "Firmware", true), "UEFI\\\\ must be ignored");
        Assert(DriverReadinessGate.IsIgnoredPnpDevice(@"SWC\\VID_04F3&PID_0001\\0", "SoftwareComponent", true), "SWC\\\\ must be ignored");
        Assert(DriverReadinessGate.IsIgnoredPnpDevice(@"PCI\\VEN_8086&DEV_0001", "Firmware", true), "Firmware class must be ignored");
        Assert(DriverReadinessGate.IsIgnoredPnpDevice(@"PCI\\VEN_8086&DEV_0002", "SoftwareComponent", true), "SoftwareComponent class must be ignored");
        Assert(!DriverReadinessGate.IsIgnoredPnpDevice(@"PCI\\VEN_8086&DEV_9A49\\0", "Display", true), "Display PCI must NOT be ignored");

        Assert(DriverReadinessGate.IsNonEssentialCompanionDevice("HID Class Settings Driver", @"HID\\TEST", "HIDClass"), "HID Class Settings Driver is companion");
        Assert(DriverReadinessGate.IsNonEssentialCompanionDevice("Synaptics HSA Device", @"SWC\\SYN", "HIDClass"), "HSA Device is companion");
        Assert(!DriverReadinessGate.IsNonEssentialCompanionDevice("HID-compliant mouse", @"HID\\VID_046D", "Mouse"), "Primary Mouse is NOT companion");

        // 2. IMP-128: HwTestLocalization.ToCanonicalSerbian (bez CJK u kanonskom JSON-u)
        HwTestLocalization.SetLanguage("zh");
        string zhExact = HwTestLocalization.Pick("CPU stres test je prekinut od strane korisnika", "CPU 压力测试已被用户中断");
        Assert(HwTestLocalization.ContainsCjk(zhExact), "UI u ZH režimu mora prikazivati CJK");
        string srExact = HwTestLocalization.ToCanonicalSerbian(zhExact);
        Assert(srExact == "CPU stres test je prekinut od strane korisnika", "ToCanonicalSerbian exact mismatch: " + srExact);
        Assert(!HwTestLocalization.ContainsCjk(srExact), "Kanonski exact ne sme imati CJK");

        string zhFmt = HwTestLocalization.PickFormat("Povišena temperatura pod opterećenjem ({0:0}°C)", "负载下温度偏高 ({0:0}°C)", 89);
        string srFmt = HwTestLocalization.ToCanonicalSerbian(zhFmt);
        Assert(!HwTestLocalization.ContainsCjk(srFmt) && srFmt.Contains("89"), "ToCanonicalSerbian template mismatch: " + srFmt);

        string zhUnreg = HwTestLocalization.ToCanonicalSerbian("测试状态 OK 99%");
        Assert(!HwTestLocalization.ContainsCjk(zhUnreg) && zhUnreg.Contains("OK 99%"), "Unregistered CJK fallback failed: " + zhUnreg);
        HwTestLocalization.SetLanguage("sr");

        // 3. IMP-115: ComputePhase6HandoverReady
        string st;
        var cleanPayload = new Dictionary<string, object>
        {
            { "autopilot", new Dictionary<string, object> { { "is_locked", false }, { "binary_verdict", "NEMA_AUTOPILOT" } } },
            { "hwtest", new Dictionary<string, object> {
                { "summary", new Dictionary<string, object> { { "fail", 0 }, { "overall", "PASS" } } },
                { "phase5_metrics", new Dictionary<string, object> { { "thermal_critical", false } } },
                { "tests", new List<object> { new Dictionary<string, object> { { "id", "auto_cpu" }, { "status", "PASS" } } } }
            } }
        };
        Assert(TelemetryService.ComputePhase6HandoverReady(cleanPayload, false, out st) && st == "COMPLETED", "Clean payload must be COMPLETED");

        var apLockedPayload = new Dictionary<string, object>
        {
            { "autopilot", new Dictionary<string, object> { { "is_locked", true }, { "binary_verdict", "IMA_AUTOPILOT" } } }
        };
        Assert(!TelemetryService.ComputePhase6HandoverReady(apLockedPayload, false, out st) && st == "NEEDS_ATTENTION", "IMA_AUTOPILOT must be NEEDS_ATTENTION");

        var apUnverifiedPayload = new Dictionary<string, object>
        {
            { "autopilot", new Dictionary<string, object> { { "is_locked", false }, { "binary_verdict", "NIJE_PROVERENO" } } }
        };
        Assert(!TelemetryService.ComputePhase6HandoverReady(apUnverifiedPayload, false, out st) && st == "NEEDS_ATTENTION", "NIJE_PROVERENO must be NEEDS_ATTENTION");

        var thermalPayload = new Dictionary<string, object>
        {
            { "autopilot", new Dictionary<string, object> { { "is_locked", false }, { "binary_verdict", "NEMA_AUTOPILOT" } } },
            { "hwtest", new Dictionary<string, object> {
                { "phase5_metrics", new Dictionary<string, object> { { "thermal_critical", true } } }
            } }
        };
        Assert(!TelemetryService.ComputePhase6HandoverReady(thermalPayload, false, out st) && st == "NEEDS_ATTENTION", "THERMAL_CRITICAL must be NEEDS_ATTENTION");

        var hwFailPayload = new Dictionary<string, object>
        {
            { "autopilot", new Dictionary<string, object> { { "is_locked", false }, { "binary_verdict", "NEMA_AUTOPILOT" } } },
            { "hwtest", new Dictionary<string, object> {
                { "summary", new Dictionary<string, object> { { "fail", 1 }, { "overall", "FAIL" } } },
                { "tests", new List<object> { new Dictionary<string, object> { { "id", "auto_gpu" }, { "status", "FAIL" } } } }
            } }
        };
        Assert(!TelemetryService.ComputePhase6HandoverReady(hwFailPayload, false, out st) && st == "NEEDS_ATTENTION", "HwTest FAIL must be NEEDS_ATTENTION");

        // 4. IMP-123: SanitizeTelemetryIpAddress
        Assert(TelemetryService.SanitizeTelemetryIpAddress("127.0.0.1") == "", "127.0.0.1 must be filtered");
        Assert(TelemetryService.SanitizeTelemetryIpAddress("127.0.1.1") == "", "127.x must be filtered");
        Assert(TelemetryService.SanitizeTelemetryIpAddress("::1") == "", "::1 must be filtered");
        Assert(TelemetryService.SanitizeTelemetryIpAddress("192.168.170.42") == "192.168.170.42", "Valid LAN IP must remain");

        // 5. IMP-128: CanonicalizeReportPayloadTextFields
        var zhReport = new Dictionary<string, object>
        {
            { "autopilot", new Dictionary<string, object> { { "tenant_domain", "无 (未分配)" }, { "autopilot_tenant", "无" } } },
            { "hwtest", new Dictionary<string, object> {
                { "tests", new List<object> { new Dictionary<string, object> { { "id", "auto_cpu" }, { "reason", "警告: 负载下温度偏高 (89°C)" } } } }
            } }
        };
        TelemetryService.CanonicalizeReportPayloadTextFields(zhReport);
        var apOut = (Dictionary<string, object>)zhReport["autopilot"];
        Assert((string)apOut["tenant_domain"] == "", "ZH placeholder tenant_domain must be empty");
        var testsOut = (List<object>)((Dictionary<string, object>)zhReport["hwtest"])["tests"];
        var t0 = (Dictionary<string, object>)testsOut[0];
        Assert(!HwTestLocalization.ContainsCjk((string)t0["reason"]), "Canonicalized hwtest reason must have no CJK: " + t0["reason"]);

        // 6. IMP-137 + IMP-123 + IMP-120: BuildHardwarePayload & CollectHeartbeatData
        var vm = new MainViewModel();
        vm.ComputerModel = "ThinkPad T14 Gen 4";
        vm.CurrentPhase = 5;
        vm.IpAddress = "127.0.0.1";
        vm.AppsSnapshot["License"] = "RUNNING";
        vm.HardwareInfo.SerialNumber = "PF4TEST01";
        vm.HardwareInfo.HasIrCamera = true;
        vm.HardwareInfo.HasFingerprint = true;
        vm.HardwareInfo.HasTouchscreen = true;
        vm.HardwareInfo.HasWwan = true;
        vm.HardwareInfo.HasEsim = true;
        vm.HardwareInfo.HasSmartCard = false;
        vm.HardwareInfo.HasNfc = true;

        var svc = new TelemetryService(vm, null);
        MethodInfo miHb = typeof(TelemetryService).GetMethod("CollectHeartbeatData", BindingFlags.Instance | BindingFlags.NonPublic);
        var hb = (Dictionary<string, object>)miHb.Invoke(svc, null);
        var hw = (Dictionary<string, object>)hb["hw"];
        Assert((bool)hw["ir_camera"] == true, "hw.ir_camera must be true");
        Assert((bool)hw["fingerprint"] == true, "hw.fingerprint must be true");
        Assert((bool)hw["touchscreen"] == true, "hw.touchscreen must be true");
        Assert((bool)hw["wwan"] == true, "hw.wwan must be true");
        Assert((bool)hw["esim"] == true, "hw.esim must be true");
        Assert((bool)hw["smart_card"] == false, "hw.smart_card must be false");
        Assert((bool)hw["nfc"] == true, "hw.nfc must be true");

        var net = (Dictionary<string, object>)hb["network"];
        Assert((string)net["ip"] == "", "Heartbeat must filter 127.0.0.1");

        var apps = (Dictionary<string, string>)hb["apps"];
        Assert(apps["License"] != "RUNNING", "License must NOT remain RUNNING in Phase 5 heartbeat");

        Console.WriteLine("ALL_V356_MONO_RUNTIME_TESTS_OK");
        return 0;
    }
}
""",
                encoding="utf-8",
            )

            out_exe = tmp / "Runner.exe"
            cmd = [
                mcs,
                "-langversion:5",
                "-target:exe",
                f"-out:{out_exe}",
                "-r:System.dll",
                "-r:System.Core.dll",
                "-r:System.Management.dll",
                "-r:WindowsBase.dll",
                str(stub_cs),
                str(UI_DIR / "JsonHelper.cs"),
                str(HWTEST_DIR / "Core" / "HwTestLocalization.cs"),
                str(HWTEST_DIR / "Core" / "DriverReadinessGate.cs"),
                str(UI_DIR / "TelemetryService.cs"),
                str(runner_cs),
            ]
            c_res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(
                c_res.returncode,
                0,
                f"Mono mcs -langversion:5 kompilacija nije uspela:\nSTDOUT:\n{c_res.stdout}\nSTDERR:\n{c_res.stderr}",
            )

            r_res = subprocess.run([mono, str(out_exe)], cwd=str(tmp), capture_output=True, text=True)
            self.assertEqual(
                r_res.returncode,
                0,
                f"Mono izvršavanje nije uspelo:\nSTDOUT:\n{r_res.stdout}\nSTDERR:\n{r_res.stderr}",
            )
            self.assertIn("ALL_V356_MONO_RUNTIME_TESTS_OK", r_res.stdout)


if __name__ == "__main__":
    unittest.main()
