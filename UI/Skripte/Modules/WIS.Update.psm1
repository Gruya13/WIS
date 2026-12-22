<#
.MODULE
    WIS.Update.psm1
.DESCRIPTION
    Windows Update COM API orkestracija, iterativni krugovi preuzimanja i instalacije drajvera i zakrpa za WIS,
    sa bezbednim pokretanjem pozadinskog radnika za aplikacije.
.COMPATIBILITY
    Windows PowerShell 5.1+
#>

function Get-WUQueueDisplay {
    param($Queue)
    $lines = @("   LISTA PREOSTALIH AZURIRANJA:")
    if (-not $Queue) {
        $lines += "      [OK] Svi paketi iz ovog kruga su uspesno instalirani!"
        return $lines
    }
    $rem = $Queue.Count
    if ($rem -eq 0) {
        $lines += "      [OK] Svi paketi iz ovog kruga su uspesno instalirani!"
        return $lines
    }
    $showMax = [math]::Min(8, $rem)
    for ($k = 0; $k -lt $showMax; $k++) {
        $lines += "      $($k + 1). $($Queue[$k].Title)"
    }
    return $lines
}

function Format-WUProgress {
    param([int]$Done, [int]$Total)
    if ($Total -le 0) { return "0 od 0 (0%)" }
    $Done = [math]::Min($Total, [math]::Max(0, $Done))
    $pct = [math]::Round(($Done / $Total) * 100)
    $slots = 18
    $filled = [math]::Min($slots, [math]::Max(0, [math]::Round(($Done / $Total) * $slots)))
    $empty = $slots - $filled
    $bar = ("=" * $filled) + ("-" * $empty)
    return "Paket $Done od $Total ($($pct)%) [$bar]"
}

function Get-WUConfigMode {
    param(
        [string]$NasShareRoot = ""
    )
    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($NasShareRoot)) {
        $nasIni = Join-Path $NasShareRoot "Wifi-Servis.ini"
        $candidates += $nasIni
    }
    $candidates += @(
        "C:\setup\Wifi-Servis.ini",
        (Join-Path $PSScriptRoot "Wifi-Servis.ini"),
        (Join-Path (Split-Path $PSScriptRoot -Parent) "Wifi-Servis.ini"),
        (Join-Path (Split-Path $PSScriptRoot -Parent) "Skripte\Wifi-Servis.ini")
    )
    if (Get-Command Get-CimInstance -ErrorAction SilentlyContinue) {
        $drives = Get-CimInstance Win32_LogicalDisk -Filter "DriveType=2" -ErrorAction SilentlyContinue
        foreach ($d in $drives) {
            $candidates += (Join-Path "$($d.DeviceID)\" "Wifi-Servis.ini")
            $candidates += (Join-Path "$($d.DeviceID)\" "Skripte\Wifi-Servis.ini")
        }
    }
    foreach ($path in $candidates) {
        if ($path -and (Test-Path $path -ErrorAction SilentlyContinue)) {
            $inWU = $false
            foreach ($line in (Get-Content $path -ErrorAction SilentlyContinue)) {
                $trimmed = $line.Trim()
                if ($trimmed -match '^\[WindowsUpdate\]') { $inWU = $true; continue }
                if ($trimmed -match '^\[' -and $inWU) { $inWU = $false }
                if ($inWU -and $trimmed -match '^Mode\s*=\s*(.+)$') {
                    return $matches[1].Trim()
                }
            }
        }
    }
    return "DriversOnly"
}

function Get-WisQuarantinedInfs {
    param([string]$LocalSetupDir = "C:\setup")
    $qFile = Join-Path $LocalSetupDir "quarantined_infs.json"
    if (-not (Test-Path $qFile -ErrorAction SilentlyContinue)) { return @() }
    try {
        $raw = Get-Content -Path $qFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
        if ([string]::IsNullOrWhiteSpace($raw)) { return @() }
        $parsed = ConvertFrom-Json -InputObject $raw -ErrorAction SilentlyContinue
        if ($null -eq $parsed) { return @() }
        return @($parsed)
    } catch {
        return @()
    }
}

function Add-WisQuarantinedInf {
    param(
        [string]$InfPath,
        [string]$Model = "Unknown",
        [string]$Reason = "CrashOrRebootLoop",
        [string]$LocalSetupDir = "C:\setup"
    )
    if ([string]::IsNullOrWhiteSpace($InfPath)) { return }
    try {
        if (-not (Test-Path $LocalSetupDir)) {
            New-Item -Path $LocalSetupDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
        }
        $qFile = Join-Path $LocalSetupDir "quarantined_infs.json"
        $qTmp = Join-Path $LocalSetupDir "quarantined_infs.tmp"
        $existing = [System.Collections.ArrayList]@()
        foreach ($item in (Get-WisQuarantinedInfs -LocalSetupDir $LocalSetupDir)) {
            if ($item) { [void]$existing.Add($item) }
        }
        $infName = [System.IO.Path]::GetFileName($InfPath)
        $already = $false
        foreach ($item in $existing) {
            if (($item.inf_path -eq $InfPath) -or ($item.inf_name -eq $infName -and $item.model -eq $Model)) {
                $already = $true
                break
            }
        }
        if (-not $already) {
            [void]$existing.Add([PSCustomObject]@{
                inf_path        = $InfPath
                inf_name        = $infName
                model           = $Model
                reason          = $Reason
                quarantined_utc = [datetime]::UtcNow.ToString("o")
            })
        }
        $json = ConvertTo-Json -InputObject @($existing) -Depth 4
        [System.IO.File]::WriteAllText($qTmp, $json, [System.Text.Encoding]::UTF8)
        Move-Item -Path $qTmp -Destination $qFile -Force -ErrorAction SilentlyContinue
    } catch {}
}

function Confirm-WisQuarantinedInfs {
    param([string]$LocalSetupDir = "C:\setup")
    $pendingFile = Join-Path $LocalSetupDir "pending_inf.json"
    if (-not (Test-Path $pendingFile -ErrorAction SilentlyContinue)) { return $false }
    try {
        $raw = Get-Content -Path $pendingFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
        if (-not [string]::IsNullOrWhiteSpace($raw)) {
            $pend = ConvertFrom-Json -InputObject $raw -ErrorAction SilentlyContinue
            if ($pend -and $pend.inf_path) {
                $mName = if ($pend.model) { [string]$pend.model } else { "Unknown" }
                Add-WisQuarantinedInf -InfPath ([string]$pend.inf_path) -Model $mName -Reason "UnexpectedRebootOrBsod" -LocalSetupDir $LocalSetupDir
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "[INF_QUARANTINE] Prethodni pokusaj instalacije INF-a '$($pend.inf_path)' (model: $mName) prekinut je neplaniranim restartom/BSOD-om — trajno stavljen u karantin." -Level "WARN" -Component "Drivers"
                }
            }
        }
    } catch {}
    Remove-Item -Path $pendingFile -Force -ErrorAction SilentlyContinue
    return $true
}

function Test-WisFirmwareOrCfuInf {
    <#
    .SYNOPSIS
        IMP-113: Detektuje i blokira Class=Firmware i poznate firmware/CFU INF pakete
        (SurfaceUEFI*, SurfaceSAM*, SurfaceME*, SurfaceTouchPadProcessorUpdate*, SurfaceCFUOverHid*, SurfaceStorageFwUpdate*, *FwUpdate*).
    #>
    [CmdletBinding()]
    param(
        [string]$InfPath = "",
        [string]$InfName = "",
        [string]$DriverClass = "",
        [string]$InfContent = ""
    )

    if (-not [string]::IsNullOrWhiteSpace($DriverClass) -and ($DriverClass.Trim() -ieq "Firmware")) {
        return $true
    }

    $fwNamePattern = '(?i)(?:^|[\\/])(?:SurfaceUEFI[^\\/]*|SurfaceSAM[^\\/]*|SurfaceME[^\\/]*|SurfaceTouchPadProcessorUpdate[^\\/]*|SurfaceCFUOverHid[^\\/]*|SurfaceStorageFwUpdate[^\\/]*|[^\\/]*FwUpdate[^\\/]*)\.inf(?:_|$)'
    if (-not [string]::IsNullOrWhiteSpace($InfName) -and ($InfName -match $fwNamePattern -or $InfName -match '(?i)(SurfaceUEFI|SurfaceSAM|SurfaceME|SurfaceTouchPadProcessorUpdate|SurfaceCFUOverHid|SurfaceStorageFwUpdate|FwUpdate|PRSpbDrv)')) {
        return $true
    }
    if (-not [string]::IsNullOrWhiteSpace($InfPath) -and ($InfPath -match '(?i)(SurfaceUEFI|SurfaceSAM|SurfaceME|SurfaceTouchPadProcessorUpdate|SurfaceCFUOverHid|SurfaceStorageFwUpdate|FwUpdate|PRSpbDrv)')) {
        return $true
    }

    $txt = $InfContent
    if ([string]::IsNullOrWhiteSpace($txt) -and -not [string]::IsNullOrWhiteSpace($InfPath)) {
        if (Test-Path -LiteralPath $InfPath -PathType Leaf -ErrorAction SilentlyContinue) {
            try {
                $txt = [System.IO.File]::ReadAllText($InfPath)
            } catch {
                try { $txt = Get-Content -LiteralPath $InfPath -Raw -ErrorAction SilentlyContinue } catch { $txt = "" }
            }
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($txt)) {
        if ($txt -match '(?mi)^\s*Class\s*=\s*Firmware\b') {
            return $true
        }
        if ($txt -match '(?i)f2e7dd72-6468-4e36-b6f1-6488f42c1b52') {
            return $true
        }
        if ($txt -match '(?i)\bUEFI\\RES_') {
            return $true
        }
        if ($txt -match '(?mi)^\s*CatalogFile[^\r\n=]*=\s*[^\r\n]*(?:SurfaceUEFI|SurfaceSAM|SurfaceME|SurfaceTouchPadProcessorUpdate|SurfaceCFUOverHid|SurfaceStorageFwUpdate|FwUpdate|PRSpbDrv)') {
            return $true
        }
        if ($txt -match '(?i)\b(?:SurfaceUEFI|SurfaceSAM|SurfaceME|SurfaceTouchPadProcessorUpdate|SurfaceCFUOverHid|SurfaceStorageFwUpdate|PRSpbDrv)\b') {
            return $true
        }
    }

    return $false
}

function Invoke-SafePnpUtilAddDriver {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,
        [string]$ModelName = "",
        [int]$TimeoutSeconds = 180,
        [string]$LocalSetupDir = "C:\setup",
        [switch]$EmitPerInfProgress
    )

    $null = Confirm-WisQuarantinedInfs -LocalSetupDir $LocalSetupDir

    if ([string]::IsNullOrWhiteSpace($ModelName)) {
        try {
            $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
            if ($cs -and $cs.Model) { $ModelName = ($cs.Model -replace '\s+', ' ').Trim() }
        } catch {}
        if ([string]::IsNullOrWhiteSpace($ModelName)) { $ModelName = "Unknown" }
    }

    $infFiles = @()
    if (Test-Path $Path -PathType Leaf -ErrorAction SilentlyContinue) {
        $infFiles = @(Get-Item -LiteralPath $Path -ErrorAction SilentlyContinue)
    } elseif (Test-Path $Path -PathType Container -ErrorAction SilentlyContinue) {
        $infFiles = @(Get-ChildItem -Path $Path -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue)
    }
    if (-not $infFiles -or $infFiles.Count -eq 0) {
        return [PSCustomObject]@{ Processed = 0; Skipped = 0; TimedOut = 0; Failed = 0 }
    }

    $quarantine = @(Get-WisQuarantinedInfs -LocalSetupDir $LocalSetupDir)
    $pendingFile = Join-Path $LocalSetupDir "pending_inf.json"
    if (-not (Test-Path $LocalSetupDir)) {
        New-Item -Path $LocalSetupDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
    }

    $processed = 0
    $skipped = 0
    $timedOut = 0
    $failed = 0
    $infIdx = 0
    $infTotal = $infFiles.Count

    foreach ($inf in $infFiles) {
        $infIdx++
        $infFull = $inf.FullName
        $infName = $inf.Name
        $isQuarantined = $false
        foreach ($q in $quarantine) {
            if ($q -and (($q.inf_path -eq $infFull) -or ($q.inf_name -eq $infName -and ($q.model -eq $ModelName -or [string]::IsNullOrWhiteSpace($q.model))))) {
                $isQuarantined = $true
                break
            }
        }
        if ($isQuarantined) {
            $skipped++
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[INF_QUARANTINE] [$infIdx/$infTotal] Preskacem karantinirani INF: $infName ($infFull)" -Level "WARN" -Component "Drivers"
            }
            continue
        }

        if (Test-WisFirmwareOrCfuInf -InfPath $infFull -InfName $infName) {
            $skipped++
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[FIRMWARE_BLOCK] [$infIdx/$infTotal] Blokiram instalaciju Firmware/CFU INF paketa: $infName ($infFull)" -Level "WARN" -Component "Drivers"
            }
            continue
        }

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "[$infIdx/$infTotal] Instaliram INF paket: $infName" -Level "INFO" -Component "Drivers"
        }
        if ($EmitPerInfProgress -and (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue)) {
            $infPct = [int][math]::Min(79, 20 + [math]::Round(($infIdx / [double][math]::Max(1, $infTotal)) * 55.0))
            Send-IpcProgress -Progress $infPct -Phase 2 -PhaseName "Drajveri" -SubPhase "Instalacija INF ($infIdx/$infTotal)" -StatusMessage "[$infIdx/$infTotal] $infName"
        }

        try {
            $pendObj = [ordered]@{
                inf_path = $infFull
                model    = $ModelName
                utc      = [datetime]::UtcNow.ToString("o")
            }
            $pendJson = $pendObj | ConvertTo-Json -Compress
            [System.IO.File]::WriteAllText($pendingFile, $pendJson, [System.Text.Encoding]::UTF8)

            $psi = New-Object System.Diagnostics.ProcessStartInfo
            $psi.FileName = "pnputil.exe"
            $psi.Arguments = "/add-driver `"$infFull`" /install"
            $psi.UseShellExecute = $false
            $psi.CreateNoWindow = $true
            $psi.RedirectStandardOutput = $true
            $psi.RedirectStandardError = $true

            $proc = [System.Diagnostics.Process]::Start($psi)
            if ($proc) {
                $exited = $proc.WaitForExit($TimeoutSeconds * 1000)
                if (-not $exited) {
                    $timedOut++
                    try { $proc.Kill() } catch {}
                    Add-WisQuarantinedInf -InfPath $infFull -Model $ModelName -Reason "Timeout${TimeoutSeconds}s" -LocalSetupDir $LocalSetupDir
                    $quarantine = @(Get-WisQuarantinedInfs -LocalSetupDir $LocalSetupDir)
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "[INF_QUARANTINE] Watchdog timeout ($($TimeoutSeconds)s) za pnputil na '$infName' — proces prekinut i INF stavljen u karantin." -Level "WARN" -Component "Drivers"
                    }
                } else {
                    $processed++
                    if ($proc.ExitCode -ne 0 -and $proc.ExitCode -ne 3010 -and $proc.ExitCode -ne 259) {
                        $failed++
                    }
                }
                try { $proc.Dispose() } catch {}
            }
        } catch {
            $failed++
        } finally {
            Remove-Item -Path $pendingFile -Force -ErrorAction SilentlyContinue
        }
    }

    return [PSCustomObject]@{
        Processed = $processed
        Skipped   = $skipped
        TimedOut  = $timedOut
        Failed    = $failed
    }
}

function Test-IsDriverUpdate {
    param($UpdateItem)
    if (-not $UpdateItem) { return $false }
    
    # 1. WUA Tip: 2 = Driver
    if ($UpdateItem.Type -eq 2) { return $true }
    
    # 2. Provera kategorija
    if ($UpdateItem.Categories) {
        foreach ($cat in $UpdateItem.Categories) {
            if ($cat.Type -match "Driver" -or $cat.Name -match "Driver") {
                return $true
            }
        }
    }
    
    # 3. Provera naslova
    $title = $UpdateItem.Title
    if ($title -match "(?i)\b(Driver|Intel|Realtek|Synaptics|AMD|NVIDIA|Qualcomm|MediaTek|Broadcom|Conexant|Elan|HPIC|Touchpad|Chipset|Graphics|Display|Sound|Audio|Camera|Bluetooth|Wireless|Wi-Fi|Net|Ethernet|LAN|PCI|ACPI|Firmware)\b") {
        if ($title -notmatch "(?i)(Cumulative Update|Kumulativno|Security Update for Windows|Windows 11 Version|Malicious Software|\.NET Framework)") {
            return $true
        }
    }
    return $false
}

function Test-IsCumulativeUpdate {
    param($UpdateItem)
    if (-not $UpdateItem) { return $false }
    $title = $UpdateItem.Title
    if ($title -match "(?i)(Cumulative Update|Kumulativno azuriranje|Security Update for Windows|Windows 11 Version.*Update)") {
        return $true
    }
    return $false
}

function Test-WisWuaFirmwareUpdate {
    <#
    .SYNOPSIS
        IMP-134 (Opcija A): Odbacuje WUA Firmware/BIOS/UEFI/TPM/ME stavke (DriverClass='Firmware'
        ili naslov/opis odgovara System Firmware|BIOS|UEFI|TPM Firmware|ME Firmware|Firmware Update),
        dok cuva normalne Net/Bluetooth/MEDIA/System drajvere.
    #>
    [CmdletBinding()]
    param(
        $UpdateItem
    )
    if ($null -eq $UpdateItem) { return $false }

    $drvClass = ""
    try {
        if ($UpdateItem.PSObject.Properties['DriverClass'] -and $UpdateItem.DriverClass) {
            $drvClass = ([string]$UpdateItem.DriverClass).Trim()
        } else {
            $tmpCls = $UpdateItem.DriverClass
            if ($tmpCls) { $drvClass = ([string]$tmpCls).Trim() }
        }
    } catch {}
    if (-not [string]::IsNullOrWhiteSpace($drvClass) -and ($drvClass -ieq "Firmware")) {
        return $true
    }

    $title = ""
    try { if ($UpdateItem.Title) { $title = ([string]$UpdateItem.Title).Trim() } } catch {}
    $desc = ""
    try {
        if ($UpdateItem.PSObject.Properties['Description'] -and $UpdateItem.Description) {
            $desc = ([string]$UpdateItem.Description).Trim()
        } else {
            $tmpDesc = $UpdateItem.Description
            if ($tmpDesc) { $desc = ([string]$tmpDesc).Trim() }
        }
    } catch {}

    $fwTextRx = '(?i)(?:\b(?:System Firmware|BIOS|UEFI|TPM Firmware|ME Firmware|Firmware Update)\b|SurfaceUEFI|SurfaceSAM|SurfaceME|SurfaceTouchPadProcessorUpdate|SurfaceCFUOverHid|SurfaceStorageFwUpdate|FwUpdate)'
    if (-not [string]::IsNullOrWhiteSpace($title) -and ($title -match $fwTextRx)) {
        return $true
    }
    if (-not [string]::IsNullOrWhiteSpace($desc) -and ($desc -match $fwTextRx)) {
        return $true
    }

    try {
        $drvHw = $null
        if ($UpdateItem.PSObject.Properties['DriverHardwareID']) {
            $drvHw = $UpdateItem.DriverHardwareID
        } else {
            $drvHw = $UpdateItem.DriverHardwareID
        }
        if ($drvHw) {
            foreach ($h in @($drvHw)) {
                if (([string]$h) -match '(?i)^UEFI\\RES_') {
                    return $true
                }
            }
        }
    } catch {}

    try {
        $bundled = $null
        if ($UpdateItem.PSObject.Properties['BundledUpdates']) {
            $bundled = $UpdateItem.BundledUpdates
        } else {
            $bundled = $UpdateItem.BundledUpdates
        }
        if ($bundled) {
            foreach ($bu in $bundled) {
                if (-not $bu) { continue }
                $bCls = ""
                try { if ($bu.DriverClass) { $bCls = ([string]$bu.DriverClass).Trim() } } catch {}
                if ($bCls -ieq "Firmware") { return $true }
                $bTitle = ""
                try { if ($bu.Title) { $bTitle = ([string]$bu.Title).Trim() } } catch {}
                if (-not [string]::IsNullOrWhiteSpace($bTitle) -and ($bTitle -match $fwTextRx)) { return $true }
                $bDesc = ""
                try { if ($bu.Description) { $bDesc = ([string]$bu.Description).Trim() } } catch {}
                if (-not [string]::IsNullOrWhiteSpace($bDesc) -and ($bDesc -match $fwTextRx)) { return $true }
            }
        }
    } catch {}

    return $false
}

function Test-WisWuaDriverMatchesTargetHwids {
    <#
    .SYNOPSIS
        IMP-119: Proverava da li bar jedan DriverHardwareID WUA drajvera pripada listi
        nedostajucih/need-only HWID-ova (izbegava skidanje vec instaliranih drajvera i 0x80240016).
    #>
    [CmdletBinding()]
    param(
        $UpdateItem,
        [string[]]$TargetHwids = @()
    )
    if ($null -eq $UpdateItem) { return $false }

    $targetExact = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $targetBase = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($th in @($TargetHwids)) {
        if ([string]::IsNullOrWhiteSpace([string]$th)) { continue }
        $tu = ([string]$th).Trim().ToUpperInvariant()
        [void]$targetExact.Add($tu)
        [void]$targetBase.Add(($tu -replace '&REV_[0-9A-F]+', ''))
    }
    if ($targetExact.Count -eq 0) { return $false }

    $itemHwids = [System.Collections.Generic.List[string]]::new()
    try {
        $drvHw = $null
        if ($UpdateItem.PSObject.Properties['DriverHardwareID']) {
            $drvHw = $UpdateItem.DriverHardwareID
        } else {
            $drvHw = $UpdateItem.DriverHardwareID
        }
        if ($drvHw) {
            foreach ($h in @($drvHw)) {
                $hs = ([string]$h).Trim()
                if (-not [string]::IsNullOrWhiteSpace($hs) -and -not $itemHwids.Contains($hs)) {
                    [void]$itemHwids.Add($hs)
                }
            }
        }
    } catch {}

    if ($itemHwids.Count -eq 0) {
        try {
            $bundled = $null
            if ($UpdateItem.PSObject.Properties['BundledUpdates']) {
                $bundled = $UpdateItem.BundledUpdates
            } else {
                $bundled = $UpdateItem.BundledUpdates
            }
            if ($bundled) {
                foreach ($bu in $bundled) {
                    if (-not $bu) { continue }
                    $bHw = $null
                    try { $bHw = $bu.DriverHardwareID } catch {}
                    if ($bHw) {
                        foreach ($h in @($bHw)) {
                            $hs = ([string]$h).Trim()
                            if (-not [string]::IsNullOrWhiteSpace($hs) -and -not $itemHwids.Contains($hs)) {
                                [void]$itemHwids.Add($hs)
                            }
                        }
                    }
                }
            }
        } catch {}
    }

    if ($itemHwids.Count -eq 0) { return $false }

    foreach ($ih in $itemHwids) {
        $iu = $ih.ToUpperInvariant()
        if ($targetExact.Contains($iu)) { return $true }
        $iuBase = $iu -replace '&REV_[0-9A-F]+', ''
        if ($targetBase.Contains($iuBase)) { return $true }

        $itemSubsys = ""
        if ($iuBase -match '(&SUBSYS_[0-9A-F]{8})') {
            $itemSubsys = $matches[1]
        }
        if ($iuBase -match '^((?:PCI|USB)\\(?:VEN|VID)_[0-9A-F]{4}&(?:DEV|PID)_[0-9A-F]{4})') {
            $venDev = $matches[1]
            foreach ($tb in $targetBase) {
                if (-not $tb.StartsWith($venDev, [System.StringComparison]::OrdinalIgnoreCase)) {
                    continue
                }
                if (-not [string]::IsNullOrWhiteSpace($itemSubsys)) {
                    if ($tb -match '(&SUBSYS_[0-9A-F]{8})') {
                        if ($matches[1].Equals($itemSubsys, [System.StringComparison]::OrdinalIgnoreCase)) {
                            return $true
                        }
                    } else {
                        return $true
                    }
                } else {
                    return $true
                }
            }
        }
    }

    return $false
}

function Restore-WisLocationConsentFromMarker {
    <#
    .SYNOPSIS
        IMP-132: Vraca originalnu vrednost HKLM Location ConsentStore (Value)
        zabelezenu u C:\setup\wis-location-prev.txt (ili 'Deny' ako nije postojala) i brise marker.
    #>
    [CmdletBinding()]
    param(
        [string]$LocalSetupDir = "C:\setup"
    )

    $markerCandidates = @(
        (Join-Path $LocalSetupDir "wis-location-prev.txt"),
        "C:\setup\wis-location-prev.txt"
    ) | Select-Object -Unique

    $markerPath = $markerCandidates | Where-Object {
        -not [string]::IsNullOrWhiteSpace($_) -and (Test-Path -LiteralPath $_ -PathType Leaf -ErrorAction SilentlyContinue)
    } | Select-Object -First 1

    if (-not $markerPath) {
        return $false
    }

    $restoreVal = "Deny"
    try {
        $rawPrev = [System.IO.File]::ReadAllText($markerPath, [System.Text.Encoding]::UTF8).Trim()
        if ($rawPrev -ieq "Allow") {
            $restoreVal = "Allow"
        } elseif ($rawPrev -ieq "Deny" -or [string]::IsNullOrWhiteSpace($rawPrev) -or $rawPrev -ieq "NONE" -or $rawPrev -ieq "MISSING") {
            $restoreVal = "Deny"
        } else {
            $restoreVal = $rawPrev
        }
    } catch {
        $restoreVal = "Deny"
    }

    $locRegPath = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\location'
    $locNonPkgRegPath = "$locRegPath\NonPackaged"
    try {
        if (-not (Test-Path -LiteralPath $locRegPath -ErrorAction SilentlyContinue)) {
            New-Item -Path $locRegPath -Force -ErrorAction Stop | Out-Null
        }
        Set-ItemProperty -Path $locRegPath -Name 'Value' -Value $restoreVal -Type String -Force -ErrorAction Stop
        if (Test-Path -LiteralPath $locNonPkgRegPath -ErrorAction SilentlyContinue) {
            Set-ItemProperty -Path $locNonPkgRegPath -Name 'Value' -Value $restoreVal -Type String -Force -ErrorAction SilentlyContinue
        }
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "[IMP-132] Vracena originalna Location ConsentStore vrednost: Value='$restoreVal' (location + NonPackaged, iz $markerPath)." -Level "INFO" -Component "Security"
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "[IMP-132] Upozorenje pri vracanju Location ConsentStore vrednosti: $($_.Exception.Message)" -Level "WARN" -Component "Security"
        }
        return $false
    } finally {
        foreach ($mp in $markerCandidates) {
            if ($mp -and (Test-Path -LiteralPath $mp -PathType Leaf -ErrorAction SilentlyContinue)) {
                Remove-Item -LiteralPath $mp -Force -ErrorAction SilentlyContinue
            }
        }
    }

    return $true
}

function Start-AppWorker {
    param(
        [string]$ScriptPath = "C:\setup\Install-ServisApps.ps1"
    )
    if ($Global:AppWorkerProc -and (-not $Global:AppWorkerProc.HasExited)) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Pozadinski radnik za aplikacije je vec aktivan (PID: $($Global:AppWorkerProc.Id))." -Level "DEBUG" -Component "Worker"
        }
        return $Global:AppWorkerProc
    }

    # Proveri da li su programi vec kompletirani
    $workerStatus = if (Get-Command Get-AppWorkerStatus -ErrorAction SilentlyContinue) { Get-AppWorkerStatus } else { $null }
    if ($workerStatus -and $workerStatus.Status -eq "Completed") {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Programi su vec kompletirani prema app_worker_status.json. Pozadinski radnik nije potreban." -Level "INFO" -Component "Worker"
        }
        return $null
    }

    $targetScript = $ScriptPath
    if (-not (Test-Path $targetScript)) {
        if ($PSCommandPath -and (Test-Path $PSCommandPath)) {
            $targetScript = $PSCommandPath
        } elseif (Test-Path "C:\setup\Install-ServisApps.ps1") {
            $targetScript = "C:\setup\Install-ServisApps.ps1"
        }
    }

    if (Test-Path $targetScript) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Pokrecem pozadinskog radnika za instalaciju programa: $targetScript -Worker `"Programs`"" -Level "STEP" -Component "Worker"
        }
        if (Get-Command Update-AppWorkerStatus -ErrorAction SilentlyContinue) {
            Update-AppWorkerStatus -Status "Running" -CurrentApp "Inicijalizacija paralelnog radnika..." -Progress 1
        }
        try {
            $Global:AppWorkerProc = Start-Process powershell.exe `
                -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$targetScript`" -Worker `"Programs`"" `
                -WindowStyle Hidden `
                -PassThru
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Pozadinski radnik uspesno pokrenut sa PID: $($Global:AppWorkerProc.Id)" -Level "SUCCESS" -Component "Worker"
            }
            return $Global:AppWorkerProc
        } catch {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Greska pri pokretanju pozadinskog radnika: $($_.Exception.Message)" -Level "ERROR" -Component "Worker"
            }
        }
    } else {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Skripta za radnika nije pronadjena na $targetScript. Programi ce biti instalirani u Fazi 4." -Level "WARN" -Component "Worker"
        }
    }
    return $null
}

function Optimize-WUPerformance {
    <#
    .SYNOPSIS
        Uklanja ogranicenja brzine za Windows Update i Delivery Optimization (WUDO),
        omogucava lokalni LAN Peering (1 Gbps razmena zakrpa medju servisnim racunarima),
        postavlja profil napajanja na High Performance i stiti Servicing Stack od Defender inspekcije.
    #>
    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "Optimizujem Windows Update i Delivery Optimization propusni opseg (LAN Peering & No Limit)..." -Level "STEP" -Component "WU-Opt"
    }

    try {
        # 1. Delivery Optimization (WUDO) polise - maksimalni protok i lokalno deljenje (LAN Peering)
        $doPath = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\DeliveryOptimization"
        if (-not (Test-Path $doPath)) { New-Item -Path $doPath -Force -ErrorAction SilentlyContinue | Out-Null }
        Set-ItemProperty -Path $doPath -Name "DODownloadMode" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $doPath -Name "DOMaxForegroundDownloadBandwidth" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $doPath -Name "DOMaxBackgroundDownloadBandwidth" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $doPath -Name "DOAbsoluteMaxDownloadBandwidth" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $doPath -Name "DOMinDiskSizeAllowedToPeer" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $doPath -Name "DOMinRAMAllowedToPeer" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue

        # 2. Windows Update polise - omoguci MU servis i spreci automatski reboot van nase kontrole
        $wuPol = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate"
        if (-not (Test-Path $wuPol)) { New-Item -Path $wuPol -Force -ErrorAction SilentlyContinue | Out-Null }
        $wuAU = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU"
        if (-not (Test-Path $wuAU)) { New-Item -Path $wuAU -Force -ErrorAction SilentlyContinue | Out-Null }
        Set-ItemProperty -Path $wuPol -Name "AllowMUUpdateService" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $wuAU -Name "NoAutoRebootWithLoggedOnUsers" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue

        # 3. Servisi za preuzimanje postavljeni na Automatic i pokrenuti
        @("wuauserv", "UsoSvc", "bits", "DoSvc") | ForEach-Object {
            Set-Service -Name $_ -StartupType Automatic -ErrorAction SilentlyContinue
            Start-Service -Name $_ -ErrorAction SilentlyContinue
        }

        # 4. Postavljanje energetskog profila na High Performance radi maksimalnog takta CPU-a pri dekompresiji zakrpa
        try {
            powercfg -setactive 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c
        } catch {}

        # 5. Privremeni izuzeci Defender-a za Servicing Stack foldere i procese
        try {
            Add-MpPreference -ExclusionPath "C:\Windows\SoftwareDistribution" -ErrorAction SilentlyContinue
            Add-MpPreference -ExclusionProcess "TiWorker.exe" -ErrorAction SilentlyContinue
            Add-MpPreference -ExclusionProcess "TrustedInstaller.exe" -ErrorAction SilentlyContinue
        } catch {}

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Windows Update i Delivery Optimization mrezne i procesorske optimizacije uspesno primenjene." -Level "SUCCESS" -Component "WU-Opt"
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Upozorenje pri podesavanju WU optimizacija: $($_.Exception.Message)" -Level "WARN" -Component "WU-Opt"
        }
    }
}

if (-not (Get-Command Get-ServisNasSettings -ErrorAction SilentlyContinue)) {
function Get-ServisNasSettings {
    <#
    .SYNOPSIS
        Ucitava parametre [ServisNas] sekcije iz Wifi-Servis.ini konfiguracije.
    #>
    $iniCandidates = @(
        "C:\setup\Wifi-Servis.ini",
        (Join-Path $PSScriptRoot "Wifi-Servis.ini"),
        (Join-Path (Split-Path $PSScriptRoot -Parent) "Wifi-Servis.ini"),
        (Join-Path (Split-Path $PSScriptRoot -Parent) "Skripte\Wifi-Servis.ini")
    )
    if ($Global:SourceRoot) {
        $iniCandidates += (Join-Path $Global:SourceRoot "Wifi-Servis.ini")
        $iniCandidates += (Join-Path $Global:SourceRoot "Skripte\Wifi-Servis.ini")
    }
    foreach ($d in (Get-PSDrive -PSProvider FileSystem -ErrorAction SilentlyContinue)) {
        $iniCandidates += (Join-Path "$($d.Root)" "Wifi-Servis.ini")
        $iniCandidates += (Join-Path "$($d.Root)" "Skripte\Wifi-Servis.ini")
    }

    $iniPath = $iniCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $iniPath) {
        return [PSCustomObject]@{
            IniPath           = $null
            Enabled           = "1"
            NasHost           = "192.168.170.254"
            ShareName         = "Servis"
            ProgramiShare     = "Programi"
            UpdatesSubfolder  = "Updates\Win11"
            Username          = "admin"
            Password          = ""
            PreInstallDrivers = "1"
            DriversSubDir     = "Drivers\Harvested\Models"
            HarvestMode       = "All"
        }
    }

    $iniContent = Get-Content $iniPath -Raw -ErrorAction SilentlyContinue
    if (-not $iniContent -or $iniContent -notmatch '(?mi)^\s*\[ServisNas\]([\s\S]*?)(?:^\s*\[|\Z)') {
        return [PSCustomObject]@{
            IniPath           = $iniPath
            Enabled           = "1"
            NasHost           = "192.168.170.254"
            ShareName         = "Servis"
            ProgramiShare     = "Programi"
            UpdatesSubfolder  = "Updates\Win11"
            Username          = "admin"
            Password          = ""
            PreInstallDrivers = "1"
            DriversSubDir     = "Drivers\Harvested\Models"
            HarvestMode       = "All"
        }
    }

    $nasSec = $matches[1]
    $enabled = if ($nasSec -match '(?mi)^[ \t]*Enabled[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "1" }
    $nasHost = if ($nasSec -match '(?mi)^[ \t]*NasHost[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "192.168.170.254" }
    $shareName = if ($nasSec -match '(?mi)^[ \t]*ShareName[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "Servis" }
    $programiShare = if ($nasSec -match '(?mi)^[ \t]*ProgramiShare[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "Programi" }
    $updatesSub = if ($nasSec -match '(?mi)^[ \t]*UpdatesSubfolder[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "Updates\Win11" }
    $user = if ($nasSec -match '(?mi)^[ \t]*Username[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "admin" }
    if ([string]::IsNullOrWhiteSpace($user) -or $user -ieq "servis") { $user = "admin" }
    $pass = if ($nasSec -match '(?mi)^[ \t]*Password[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "" }
    if ([string]::IsNullOrWhiteSpace($pass) -or $pass -eq "promeni_lozinku" -or $pass -eq "CHANGE_ME") { $pass = "" }
    $preInstall = if ($nasSec -match '(?mi)^[ \t]*PreInstallDrivers[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "1" }
    $driversSub = if ($nasSec -match '(?mi)^[ \t]*DriversSubDir[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "Drivers\Harvested\Models" }
    $harvestMode = if ($nasSec -match '(?mi)^[ \t]*HarvestMode[ \t]*=[ \t]*([^\r\n#;]+)') { $matches[1].Trim() } else { "All" }

    return [PSCustomObject]@{
        IniPath           = $iniPath
        Enabled           = $enabled
        NasHost           = $nasHost
        ShareName         = $shareName
        ProgramiShare     = $programiShare
        UpdatesSubfolder  = $updatesSub
        Username          = $user
        Password          = $pass
        PreInstallDrivers = $preInstall
        DriversSubDir     = $driversSub
        HarvestMode       = $harvestMode
    }
}
}

if (-not (Get-Command Test-NasHostOnline -ErrorAction SilentlyContinue)) {
function Test-NasHostOnline {
    param([string]$NasHost)
    if ([string]::IsNullOrWhiteSpace($NasHost)) { return $false }
    $nasOnline = $false
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $ar = $tcp.BeginConnect($NasHost, 445, $null, $null)
        $ok = $ar.AsyncWaitHandle.WaitOne(1500, $false)
        if ($ok -and $tcp.Connected) {
            $nasOnline = $true
            $tcp.EndConnect($ar)
        }
        $tcp.Close()
    } catch { $nasOnline = $false }

    if (-not $nasOnline) {
        try {
            $nasOnline = Test-Connection -ComputerName $NasHost -Count 1 -Quiet -ErrorAction SilentlyContinue
        } catch { $nasOnline = $false }
    }
    return $nasOnline
}
}

function Get-CleanComputerModel {
    $rawModel = "GenericPC"
    try {
        $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
        if ($cs -and $cs.Model) { $rawModel = $cs.Model }
    } catch {}

    $cleanModel = ($rawModel -replace '[^\w\.\-\s]', '' -replace '\s+', '_').Trim()
    if ([string]::IsNullOrWhiteSpace($cleanModel) -or $cleanModel -match '^To_Be_Filled') {
        $cleanModel = "Unknown_Model"
    }
    return $cleanModel
}

function Test-IsGenericComputerModel {
    <#
    .SYNOPSIS
        Proverava da li je ocitani naziv modela genericki (GenericPC, Unknown_Model, System_Product_Name itd.).
    #>
    param([string]$CleanModel)
    if ([string]::IsNullOrWhiteSpace($CleanModel)) { return $true }
    return ($CleanModel -match '^(?i)(GenericPC|Unknown_Model|System_Product_Name|To_Be_Filled.*|Default_string|Desktop|All_Series)$')
}

function Install-DriverTarArchive {
    <#
    .SYNOPSIS
        Raspakuje single-stream .tar arhivu drajvera i instalira .inf pakete preko pnputil.exe.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$TarPath,

        [Parameter(Mandatory = $true)]
        [string]$CleanModel,

        [Parameter(Mandatory = $false)]
        [string]$ExtractRoot = "",

        [Parameter(Mandatory = $false)]
        [string]$SourceLabel = "NAS",

        [Parameter(Mandatory = $false)]
        [string[]]$TargetHwids = @()
    )

    if (-not (Test-Path $TarPath -ErrorAction SilentlyContinue)) {
        throw "Arhiva drajvera ne postoji na putanji: $TarPath"
    }

    $ownsWorkDir = [string]::IsNullOrWhiteSpace($ExtractRoot)
    $workDir = if ($ownsWorkDir) {
        Join-Path $env:TEMP ("WIS_Drivers_" + [Guid]::NewGuid().ToString().Substring(0,8))
    } else {
        $ExtractRoot
    }

    try {
        if (-not (Test-Path $workDir)) {
            New-Item -Path $workDir -ItemType Directory -Force | Out-Null
        }

        & tar.exe -xf "$TarPath" -C "$workDir" 2>$null
        $tarExit = $LASTEXITCODE
        $extractedScripts = @(Get-ChildItem -Path $workDir -Recurse -File -ErrorAction SilentlyContinue | Where-Object {
            $_.Extension -in @('.ps1', '.psm1', '.bat', '.cmd', '.vbs', '.js', '.jse', '.wsf', '.wsh', '.hta')
        })
        if ($extractedScripts.Count -gt 0) {
            $verifiedDriverFolders = @{}
            $allowedSignedScripts = @()
            $untrustedScripts = @()
            $resolvedWorkRoot = [System.IO.Path]::GetFullPath($workDir).TrimEnd('\', '/')

            foreach ($sf in $extractedScripts) {
                $isTrustedPkgScript = $false
                try {
                    $resolvedScriptFull = [System.IO.Path]::GetFullPath($sf.FullName)
                    if ($resolvedScriptFull.Length -gt ($resolvedWorkRoot.Length + 1)) {
                        $relPath = $resolvedScriptFull.Substring($resolvedWorkRoot.Length + 1).TrimStart('\', '/')
                        $relParts = @($relPath -split '[\\/]' | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
                        if ($relParts.Count -ge 2) {
                            $topFolder = $relParts[0]
                            if (-not $verifiedDriverFolders.ContainsKey($topFolder)) {
                                $pkgDir = Join-Path $workDir $topFolder
                                $pkgInfs = @(Get-ChildItem -Path $pkgDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue)
                                $pkgCats = @(Get-ChildItem -Path $pkgDir -Filter "*.cat" -Recurse -File -ErrorAction SilentlyContinue)
                                $hasValidSig = $false
                                if ($pkgInfs.Count -gt 0 -and $pkgCats.Count -gt 0) {
                                    foreach ($cat in $pkgCats) {
                                        try {
                                            $sig = Get-AuthenticodeSignature -FilePath $cat.FullName -ErrorAction SilentlyContinue
                                            if ($sig -and $sig.Status -eq 'Valid') {
                                                $hasValidSig = $true
                                                break
                                            }
                                        } catch {}
                                    }
                                }
                                $verifiedDriverFolders[$topFolder] = $hasValidSig
                            }
                            $isTrustedPkgScript = [bool]$verifiedDriverFolders[$topFolder]
                        }
                    }
                } catch {
                    $isTrustedPkgScript = $false
                }

                if ($isTrustedPkgScript) {
                    $allowedSignedScripts += $sf
                } else {
                    $untrustedScripts += $sf
                }
            }

            if ($untrustedScripts.Count -gt 0) {
                throw "Bezbednosna blokada: paket drajvera ($CleanModel.tar) sadrzi nedozvoljene skripte ($($untrustedScripts[0].Name))."
            }
            if ($allowedSignedScripts.Count -gt 0 -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
                Write-ServisLog "Install-DriverTarArchive: Dozvoljeno $($allowedSignedScripts.Count) pratecih fajlova unutar digitalno potpisanih drajver paketa (npr. $($allowedSignedScripts[0].Name))." -Level "DEBUG" -Component "NAS"
            }
        }
        $extractedCats = @(Get-ChildItem -Path $workDir -Filter "*.cat" -Recurse -File -ErrorAction SilentlyContinue)
        $extractedInfs = @(Get-ChildItem -Path $workDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue)
        if ($tarExit -ne 0 -or $extractedInfs.Count -eq 0) {
            throw "Raspakivanje $CleanModel.tar nije proizvelo validne .inf fajlove (ExitCode=$tarExit, INF=$($extractedInfs.Count))."
        }
        if ($extractedCats.Count -eq 0 -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
            Write-ServisLog "Install-DriverTarArchive: Upozorenje — arhiva $CleanModel.tar nema .cat potpisne kataloge ($($extractedInfs.Count) .inf)." -Level "WARN" -Component "NAS"
        }

        # IMP-113: Ukloni sve Firmware/CFU pakete pre instalacije i postuj ciljani TargetHwids filter (zastita ispravnih OEM drajvera)
        $allowedInfs = [System.Collections.Generic.List[object]]::new()
        $blockedFwCount = 0
        foreach ($eInf in $extractedInfs) {
            if (Test-WisFirmwareOrCfuInf -InfPath $eInf.FullName -InfName $eInf.Name) {
                $blockedFwCount++
                continue
            }
            [void]$allowedInfs.Add($eInf)
        }
        if ($blockedFwCount -gt 0 -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
            Write-ServisLog "[FIRMWARE_BLOCK] Install-DriverTarArchive ($CleanModel): blokirano $blockedFwCount Firmware/CFU .inf paketa." -Level "WARN" -Component "NAS"
        }

        $cleanTargets = @($TargetHwids | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
        if ($cleanTargets.Count -gt 0 -and $allowedInfs.Count -gt 0) {
            $filteredInfs = @()
            if (Get-Command Select-RelevantDriverInfFiles -ErrorAction SilentlyContinue) {
                try {
                    $filteredInfs = @(Select-RelevantDriverInfFiles -InfFiles @($allowedInfs) -TargetHwids $cleanTargets)
                } catch {
                    $filteredInfs = @()
                }
            }
            if ($filteredInfs.Count -gt 0) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "[IMP-113] Install-DriverTarArchive ($CleanModel): ciljani HWID filter zadrzao $($filteredInfs.Count)/$($allowedInfs.Count) relevantnih .inf paketa." -Level "INFO" -Component "NAS"
                }
                foreach ($tInf in $filteredInfs) {
                    $null = Invoke-SafePnpUtilAddDriver -Path $tInf.FullName -ModelName $CleanModel
                }
            } else {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "[IMP-113] Install-DriverTarArchive ($CleanModel): nijedan .inf u arhivi ne poklapa ciljane nedostajuce HWID-ove — preskacem slepu instalaciju svih $($allowedInfs.Count) paketa." -Level "INFO" -Component "NAS"
                }
            }
        } elseif ($allowedInfs.Count -gt 0) {
            $null = Invoke-SafePnpUtilAddDriver -Path $workDir -ModelName $CleanModel
        }
        Start-Sleep -Seconds 3

        $unresolvedDevs = @()
        try {
            if (Get-Command Get-PnpDevice -ErrorAction SilentlyContinue) {
                $unresolvedDevs = @(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
                    $_.ConfigManagerErrorCode -ne 0 -and
                    $_.ConfigManagerErrorCode -notin @(14, 22, 45) -and
                    $_.Class -notin @('Printer', 'PrintQueue', 'SoftwareDevice') -and
                    $_.InstanceId -notmatch '^(ROOT|SWD)\\'
                })
            }
        } catch {}

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Pre-instalacija drajvera za model $CleanModel ($SourceLabel) iz single-stream arhive uspesno izvrsena ($($extractedInfs.Count) .inf). Preostalo neprepoznatih uredjaja: $($unresolvedDevs.Count)." -Level "SUCCESS" -Component "NAS"
        }
        if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
            Show-ServisDashboard -LiveStatus "[OK] Drajveri za $CleanModel uspesno instalirani ($SourceLabel / $CleanModel.tar)"
        }
        return $true
    } finally {
        if ($ownsWorkDir -and $workDir -and (Test-Path $workDir)) {
            Remove-Item -Path $workDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

function Get-WisDevicesNeedingOemDrivers {
    <#
    .SYNOPSIS
        IMP-113: Detektuje iskljucivo PnP uredjaje kojima zaista fali OEM drajver:
        (a) ConfigManagerErrorCode van @(0, 14, 22, 45) (ignorisuci ROOT\*, SWD\*, Printer, PrintQueue, SoftwareDevice),
        (b) uredjaje na kljucnim klasama (Display, MEDIA/Audio, Net, Bluetooth, Biometric, Camera/Image,
            HIDClass/Mouse touchpad, bus/chipset SST/I2C/SPI/SerialHub) na generickom Microsoft inbox drajveru bez aktivnog oem*.inf.
        Zlatno pravilo: uredjaj sa ConfigManagerErrorCode == 0 i aktivnim oem*.inf je strogo zasticen.
    #>
    [CmdletBinding()]
    param(
        [object[]]$PnpEntities = $null,
        [object[]]$SignedDrivers = $null
    )

    $allPnp = @()
    if ($null -ne $PnpEntities) {
        $allPnp = @($PnpEntities)
    } else {
        try {
            $allPnp = @(Get-CimInstance Win32_PnPEntity -ErrorAction Stop)
        } catch {
            try { $allPnp = @(Get-WmiObject Win32_PnPEntity -ErrorAction SilentlyContinue) } catch {}
        }
    }

    $allSigned = @()
    if ($null -ne $SignedDrivers) {
        $allSigned = @($SignedDrivers)
    } else {
        try {
            $allSigned = @(Get-CimInstance Win32_PnPSignedDriver -ErrorAction Stop)
        } catch {
            try { $allSigned = @(Get-WmiObject Win32_PnPSignedDriver -ErrorAction SilentlyContinue) } catch {}
        }
    }

    # Mapa aktivno potpisanih drajvera po DeviceID (case-insensitive)
    $signedMap = @{}
    foreach ($sd in $allSigned) {
        if (-not $sd -or [string]::IsNullOrWhiteSpace([string]$sd.DeviceID)) { continue }
        $sdKey = ([string]$sd.DeviceID).Trim().ToUpperInvariant()
        $infStr = if ($sd.InfName) { ([string]$sd.InfName).Trim() } else { "" }
        $hasOem = ($infStr -match '(?i)^oem\d+\.inf$')
        $provStr = if ($sd.DriverProviderName) { ([string]$sd.DriverProviderName).Trim() } else { "" }
        $clsStr = if ($sd.DeviceClass) { ([string]$sd.DeviceClass).Trim() } else { "" }
        # Ako vec postoji unos za isti DeviceID, prednost ima onaj sa aktivnim oem*.inf
        if (-not $signedMap.ContainsKey($sdKey) -or $hasOem) {
            $signedMap[$sdKey] = [PSCustomObject]@{
                InfName            = $infStr
                DriverProviderName = $provStr
                DeviceClass        = $clsStr
                HasOemInf          = $hasOem
            }
        }
    }

    $ignoredClasses = @('Printer', 'PrintQueue', 'SoftwareDevice')
    $results = [System.Collections.Generic.List[object]]::new()
    $seenIds = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)

    foreach ($dev in $allPnp) {
        if (-not $dev) { continue }
        $devId = if ($dev.DeviceID) { ([string]$dev.DeviceID).Trim() } else { "" }
        if ([string]::IsNullOrWhiteSpace($devId)) { continue }
        if ($devId -match '^(?i)(ROOT|SWD)\\') { continue }

        $devClass = if ($dev.PNPClass) { ([string]$dev.PNPClass).Trim() } else { "" }
        if ($devClass -and ($ignoredClasses -contains $devClass)) { continue }

        $hwids = @($dev.HardwareID | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) } | ForEach-Object { ([string]$_).Trim() })
        if ($hwids.Count -eq 0) { continue }

        $errCode = 0
        if ($null -ne $dev.ConfigManagerErrorCode) {
            try { $errCode = [int]$dev.ConfigManagerErrorCode } catch { $errCode = 0 }
        }

        $devKey = $devId.ToUpperInvariant()
        $sInfo = if ($signedMap.ContainsKey($devKey)) { $signedMap[$devKey] } else { $null }
        $hasActiveOemInf = ($null -ne $sInfo) -and ([bool]$sInfo.HasOemInf)

        # ZLATNO PRAVILO: Uredjaj sa ConfigManagerErrorCode == 0 i aktivno potpisanim oem*.inf je strogo zasticen
        if ($errCode -eq 0 -and $hasActiveOemInf) {
            continue
        }

        $devName = if ($dev.Name) { ([string]$dev.Name).Trim() } elseif ($dev.Description) { ([string]$dev.Description).Trim() } else { $devId }
        $devDesc = if ($dev.Description) { ([string]$dev.Description).Trim() } else { "" }
        $combinedText = "$devName $devDesc $($hwids -join ' ')"
        $needReason = ""

        # (a) PnP uredjaji sa greskom van @(0, 14, 22, 45)
        if ($errCode -notin @(0, 14, 22, 45)) {
            $needReason = "PnPError(Code=$errCode)"
        } elseif ($errCode -eq 0 -and (-not $hasActiveOemInf)) {
            # (b) Uredjaji na kljucnim klasama na generickom Microsoft inbox drajveru bez aktivnog oem*.inf
            $infNameLow = if ($sInfo -and $sInfo.InfName) { $sInfo.InfName.ToLowerInvariant() } else { "" }
            $provName = if ($sInfo -and $sInfo.DriverProviderName) { $sInfo.DriverProviderName } else { "" }
            $isInboxDriver = [string]::IsNullOrWhiteSpace($infNameLow) -or (
                ($infNameLow -notmatch '^oem\d+\.inf$') -and (
                    [string]::IsNullOrWhiteSpace($provName) -or
                    ($provName -match '(?i)^(Microsoft|Standard|Generic|\(Standard)')
                )
            )

            if ($isInboxDriver) {
                $effClass = if (-not [string]::IsNullOrWhiteSpace($devClass)) { $devClass } elseif ($sInfo -and $sInfo.DeviceClass) { $sInfo.DeviceClass } else { "" }
                $isKeyInboxMatch = $false
                $matchTag = ""

                if (($effClass -ieq "Display" -or $infNameLow -eq "basicdisplay.inf") -and ($devId -match '^(?i)(PCI|ACPI|DISPLAY)\\')) {
                    $isKeyInboxMatch = $true
                    $matchTag = "Display"
                } elseif (($effClass -ieq "MEDIA" -or $effClass -ieq "Audio") -and ($devId -match '^(?i)(PCI|HDAUDIO|INTELAUDIO|ACPI)\\')) {
                    $isKeyInboxMatch = $true
                    $matchTag = "Audio"
                } elseif ($effClass -ieq "Net" -and ($devId -match '^(?i)(PCI|ACPI|SD)\\') -and ($devName -notmatch '(?i)WAN Miniport|Kernel Debug|Loopback|Hyper-V|Bluetooth Device|TAP-|Virtual')) {
                    $isKeyInboxMatch = $true
                    $matchTag = "Net"
                } elseif ($effClass -ieq "Bluetooth" -and ($devId -match '^(?i)(USB|PCI|ACPI|SD)\\') -and ($devName -notmatch '(?i)Enumerator|RFCOMM|Protocol TDI|Avrcp|Transport')) {
                    $isKeyInboxMatch = $true
                    $matchTag = "Bluetooth"
                } elseif ($effClass -ieq "Biometric" -and ($devId -match '^(?i)(USB|PCI|ACPI|HID)\\')) {
                    $isKeyInboxMatch = $true
                    $matchTag = "Biometric"
                } elseif (($effClass -ieq "Camera" -or $effClass -ieq "Image") -and ($devId -match '^(?i)(USB|PCI|ACPI|DISPLAY)\\')) {
                    $isKeyInboxMatch = $true
                    $matchTag = "Camera"
                } elseif (($effClass -ieq "HIDClass" -or $effClass -ieq "Mouse") -and (
                    ($combinedText -match '(?i)(Touchpad|TrackPad|Precision\s*Touch|I2C\s*HID|Surface.*Touch|Surface.*HID|HID-compliant\s*touch\s*pad|PNP0C50)') -or
                    ($devId -match '^(?i)HID\\(VEN_|MSFT00|ELAN|SYN|ALPS|DLL0|CUST00|GXTP|FTSC|MSHW)') -or
                    ($devId -match '^(?i)ACPI\\(PNP0C50|ELAN|SYN|ALPS|MSFT00|MSHW)')
                )) {
                    $isKeyInboxMatch = $true
                    $matchTag = "Touchpad/HID"
                } elseif (($devId -match '^(?i)(PCI\\VEN_|ACPI\\)') -and (
                    $combinedText -match '(?i)\b(SST|Smart\s*Sound|I2C|SPI|Quick\s*SPI|Serial\s*IO|SerialHub|Serial\s*Hub|LPSS|SMBus|Management\s*Engine|HECI|GPIO\s*Controller|UART\s*Controller)\b'
                )) {
                    $isKeyInboxMatch = $true
                    $matchTag = "Bus/Chipset"
                }

                if ($isKeyInboxMatch) {
                    $needReason = "GenericInbox($matchTag)"
                }
            }
        }

        if (-not [string]::IsNullOrWhiteSpace($needReason) -and $seenIds.Add($devId)) {
            [void]$results.Add([PSCustomObject]@{
                DeviceID               = $devId
                Name                   = $devName
                PNPClass               = $devClass
                ConfigManagerErrorCode = $errCode
                HardwareID             = @($hwids)
                InfName                = if ($sInfo) { $sInfo.InfName } else { "" }
                DriverProviderName     = if ($sInfo) { $sInfo.DriverProviderName } else { "" }
                NeedReason             = $needReason
                IsError                = ($errCode -notin @(0, 14, 22, 45))
            })
        }
    }

    return @($results)
}

function Invoke-WisEarlyOemPrefetch {
    <#
    .SYNOPSIS
        IMP-98: Rani, lagani i vidljivo logovan P2 OEM prefetch poziv ka ServiceHub-u
        (POST /api/drivers/pool/bundle sa metadata_only=true + manufacturer + model + system_sku)
        za podrzane OEM modele (uklj. Surface Laptop 6/7). Ne preuzima nikakav .tar paket (0 MB).
    #>
    [CmdletBinding()]
    param(
        [string]$HubUrl = "",
        [string]$CleanModel = "",
        [string]$Manufacturer = "",
        [string]$SystemSku = "",
        [switch]$Force
    )

    try {
        if ([string]::IsNullOrWhiteSpace($HubUrl) -and (Get-Command Get-WisUpdateHubEndpoint -ErrorAction SilentlyContinue)) {
            $HubUrl = Get-WisUpdateHubEndpoint
        }
        if ([string]::IsNullOrWhiteSpace($HubUrl)) {
            return $false
        }
        $baseUrl = $HubUrl.TrimEnd('/')

        $rawModel = ""
        try {
            $csPref = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
            if ($csPref) {
                if ([string]::IsNullOrWhiteSpace($Manufacturer) -and $csPref.Manufacturer) {
                    $Manufacturer = ($csPref.Manufacturer -replace '\s+', ' ').Trim()
                }
                if ($csPref.Model) {
                    $rawModel = ($csPref.Model -replace '\s+', ' ').Trim()
                }
                if ([string]::IsNullOrWhiteSpace($SystemSku) -and $csPref.PSObject.Properties['SystemSKUNumber'] -and $csPref.SystemSKUNumber) {
                    $SystemSku = ([string]$csPref.SystemSKUNumber).Trim()
                }
            }
        } catch {}

        if ([string]::IsNullOrWhiteSpace($CleanModel)) {
            $CleanModel = if (-not [string]::IsNullOrWhiteSpace($rawModel)) { $rawModel } else { Get-CleanComputerModel }
        }
        $sanitizedCheckModel = Get-CleanComputerModel
        if ([string]::IsNullOrWhiteSpace($CleanModel) -or (Test-IsGenericComputerModel -CleanModel $sanitizedCheckModel)) {
            return $false
        }

        $vendorProbe = "$Manufacturer $CleanModel $SystemSku"
        $isSupportedOem = ($vendorProbe -match '(?i)(Microsoft|Surface|Dell|Latitude|OptiPlex|Precision|XPS|Vostro|Inspiron|Lenovo|ThinkPad|ThinkBook|ThinkCentre|IdeaPad|Yoga|HP|Hewlett|EliteBook|ProBook|ZBook|Pavilion|Envy|Omen|Victus|OmniBook|ASUS|ZenBook|VivoBook|ExpertBook|ProArt|Acer|Aspire|TravelMate|Swift|Extensa|Veriton|Predator|Fujitsu|LifeBook|MSI|Micro-Star|Prestige|Modern|Katana|Stealth|Creator|Dynabook|Toshiba|Tecra|Portege)')
        if (-not $isSupportedOem) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[OEM_PREFETCH] Model '$Manufacturer / $CleanModel' ne pripada podrzanim OEM vendori listama; preskacem rani prefetch." -Level "DEBUG" -Component "NAS"
            }
            return $false
        }

        $prefetchKey = "$($Manufacturer.ToLowerInvariant())|$($CleanModel.ToLowerInvariant())|$($SystemSku.ToLowerInvariant())"
        if (-not $Force -and $Global:WisEarlyOemPrefetchKey -eq $prefetchKey) {
            return $true
        }

        $prefetchUrl = "$baseUrl/api/drivers/pool/bundle"
        $prefObj = [ordered]@{
            model         = $CleanModel
            manufacturer  = $Manufacturer
            system_sku    = $SystemSku
            metadata_only = $true
        }
        $prefBody = ($prefObj | ConvertTo-Json -Compress)
        $headers = @{ "Content-Type" = "application/json; charset=utf-8" }
        $clientTok = ""
        if (Get-Command Get-ServisHubClientToken -ErrorAction SilentlyContinue) {
            try { $clientTok = Get-ServisHubClientToken } catch {}
        }
        if (-not [string]::IsNullOrWhiteSpace($clientTok)) {
            $headers["X-ServisHub-Client-Token"] = $clientTok
        }

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "[OEM_PREFETCH] Saljem rani P2 OEM prefetch zahtev ka ServiceHub-u ($prefetchUrl) za '$Manufacturer' / '$CleanModel' (SKU: '$SystemSku')..." -Level "INFO" -Component "NAS"
        }

        $resp = Invoke-RestMethod -Uri $prefetchUrl -Method Post -Headers $headers -Body $prefBody -TimeoutSec 15 -ErrorAction Stop
        $Global:WisEarlyOemPrefetchKey = $prefetchKey

        $availTxt = if ($resp -and $resp.PSObject.Properties['available']) { [string]$resp.available } else { "unknown" }
        $pkgCntTxt = if ($resp -and $resp.PSObject.Properties['package_count']) { [string]$resp.package_count } else { "0" }
        $srcTxt = if ($resp -and $resp.PSObject.Properties['sources'] -and $resp.sources) { (@($resp.sources) -join ",") } else { "none" }

        $okMsg = "[OEM_PREFETCH] Rani P2 OEM prefetch evidentiran na ServiceHub-u za '$Manufacturer / $CleanModel' (SKU='$SystemSku'): available=$availTxt, packages=$pkgCntTxt, sources=[$srcTxt]."
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog $okMsg -Level "INFO" -Component "NAS"
        }
        if (Get-Command Send-IpcLog -ErrorAction SilentlyContinue) {
            Send-IpcLog -Message $okMsg -Level "INFO" -Tag "[OEM_PREFETCH]"
        }
        return $true
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "[OEM_PREFETCH] Upozorenje pri ranom P2 OEM prefetch pozivu za '$Manufacturer / $CleanModel' (SKU='$SystemSku'): $($_.Exception.Message)" -Level "WARN" -Component "NAS"
        }
        return $false
    }
}

function Invoke-DriverPoolBundleInstall {
    <#
    .SYNOPSIS
        Preuzima i instalira jedinstveni deduplikovani paket drajvera sa ServiceHub Driver Pool API-ja (/api/drivers/pool/bundle).
    .COMPATIBILITY
        Windows PowerShell 5.1+
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$HubUrl,

        [Parameter(Mandatory = $false)]
        [string]$CleanModel = "",

        [Parameter(Mandatory = $false)]
        [string]$Manufacturer = "",

        [Parameter(Mandatory = $false)]
        [string]$SystemSku = "",

        [Parameter(Mandatory = $false)]
        [string[]]$MissingHwids = @(),

        [Parameter(Mandatory = $false)]
        [string[]]$AllHwids = @()
    )

    if ([string]::IsNullOrWhiteSpace($HubUrl)) { return $false }
    $baseUrl = $HubUrl.TrimEnd('/')
    $missItems = @($MissingHwids | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
    $allItems = @($AllHwids | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -First 80 -Unique)

    if ([string]::IsNullOrWhiteSpace($CleanModel) -and $missItems.Count -eq 0 -and $allItems.Count -eq 0) {
        return $false
    }

    $safeLbl = if ([string]::IsNullOrWhiteSpace($CleanModel)) { "PoolHardware" } else { $CleanModel }

    # IMP-117: Prikupi ciljane Need-Only HWID-ove (Get-WisDevicesNeedingOemDrivers uklj. PCI basicdisplay.inf + spojeno sa -MissingHwids)
    $needOnlySet = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($mh in $missItems) {
        $mhs = ([string]$mh).Trim()
        if (-not [string]::IsNullOrWhiteSpace($mhs)) { [void]$needOnlySet.Add($mhs) }
    }
    try {
        if (Get-Command Get-WisDevicesNeedingOemDrivers -ErrorAction SilentlyContinue) {
            $neededOemDevs = @(Get-WisDevicesNeedingOemDrivers)
            foreach ($nd in $neededOemDevs) {
                if (-not $nd -or -not $nd.HardwareID) { continue }
                foreach ($nh in @($nd.HardwareID)) {
                    $nhs = ([string]$nh).Trim()
                    if (-not [string]::IsNullOrWhiteSpace($nhs)) { [void]$needOnlySet.Add($nhs) }
                }
            }
        }
    } catch {}
    try {
        if (Get-Command Get-WisProblematicDevicesForStaging -ErrorAction SilentlyContinue) {
            $basicGpuDevs = @(Get-WisProblematicDevicesForStaging)
            foreach ($bd in $basicGpuDevs) {
                if (-not $bd -or -not $bd.HardwareID) { continue }
                foreach ($bh in @($bd.HardwareID)) {
                    $bhs = ([string]$bh).Trim()
                    if (-not [string]::IsNullOrWhiteSpace($bhs)) { [void]$needOnlySet.Add($bhs) }
                }
            }
        }
    } catch {}
    $needOnlyHwids = @($needOnlySet)

    if ($needOnlyHwids.Count -eq 0) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "[IMP-117] Invoke-DriverPoolBundleInstall ($safeLbl): Device Manager je cist i GPU ima OEM/WHQL drajver (0 ciljnih HWID-ova) — preskacem preuzimanje i pnputil petlju za 0s." -Level "INFO" -Component "NAS"
        }
        return $true
    }

    # IMP-126: Kada je prosledjen -MissingHwids (ciljani P2/P5 oporavak), salji ISKLJUCIVO missing_hwids (mikro-bundle)
    # bez AllHwids i spreci duplo skidanje punog model bundle-a u istoj sesiji.
    $isTargetedMicroBundle = ($missItems.Count -gt 0)
    $requestMissItems = if ($isTargetedMicroBundle) { $missItems } else { $needOnlyHwids }
    if ($isTargetedMicroBundle) {
        $allItems = @()
    } else {
        if (-not $Global:WisDriverPoolFullDownloadedModels) {
            $Global:WisDriverPoolFullDownloadedModels = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
        }
        if ($Global:WisDriverPoolFullDownloadedModels.Contains($safeLbl)) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[IMP-126] Invoke-DriverPoolBundleInstall ($safeLbl): Puni bundle za ovaj model je vec preuzet u ovoj sesiji — preskacem duplo skidanje." -Level "INFO" -Component "NAS"
            }
            return $false
        }
    }

    $effectiveSku = $SystemSku
    if ([string]::IsNullOrWhiteSpace($effectiveSku)) {
        try {
            $csSkuPool = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
            if ($csSkuPool -and $csSkuPool.PSObject.Properties['SystemSKUNumber'] -and $csSkuPool.SystemSKUNumber) {
                $effectiveSku = ([string]$csSkuPool.SystemSKUNumber).Trim()
            }
        } catch {}
    }

    $bundleUrl = "$baseUrl/api/drivers/pool/bundle"
    if ($requestMissItems.Count -gt 0) {
        $queryHwids = @($requestMissItems | Select-Object -First 25 | ForEach-Object { [Uri]::EscapeDataString([string]$_) })
        $hwidsQueryVal = ($queryHwids -join ",")
        if ($hwidsQueryVal.Length -le 1800) {
            $bundleUrl = "$bundleUrl`?hwids=$hwidsQueryVal"
        }
        if ($isTargetedMicroBundle -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
            Write-ServisLog "[IMP-126] Invoke-DriverPoolBundleInstall ($safeLbl): Ciljani mikro-bundle zahtev sa $($requestMissItems.Count) missing_hwids (bez punog bundle-a)." -Level "INFO" -Component "NAS"
        }
    }

    $missArrJson = "[" + ((@($requestMissItems | ForEach-Object { ConvertTo-Json -InputObject ([string]$_) -Compress })) -join ",") + "]"
    $allArrJson = "[" + ((@($allItems | ForEach-Object { ConvertTo-Json -InputObject ([string]$_) -Compress })) -join ",") + "]"
    $bodyObj = [ordered]@{
        model         = $CleanModel
        manufacturer  = $Manufacturer
        system_sku    = $effectiveSku
        missing_hwids = "__WIS_MISS_HWIDS__"
        hwids         = "__WIS_ALL_HWIDS__"
    }
    $bodyJson = ($bodyObj | ConvertTo-Json -Compress).Replace('"__WIS_MISS_HWIDS__"', $missArrJson).Replace('"__WIS_ALL_HWIDS__"', $allArrJson)

    $localTemp = Join-Path $env:TEMP ("WIS_DriverPool_" + [Guid]::NewGuid().ToString().Substring(0, 8))
    $localTar = Join-Path $localTemp "$safeLbl.tar"
    $reqStream = $null
    $resp = $null
    $inStream = $null
    $outStream = $null
    $swPool = [System.Diagnostics.Stopwatch]::StartNew()

    try {
        try {
            [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls12
        } catch {}

        if (-not (Test-Path $localTemp)) {
            New-Item -Path $localTemp -ItemType Directory -Force | Out-Null
        }

        $req = [System.Net.HttpWebRequest]::Create($bundleUrl)
        $req.Method = "POST"
        $req.ContentType = "application/json; charset=utf-8"
        $req.Timeout = 120000
        $req.ReadWriteTimeout = 300000
        $req.UserAgent = "WIS-DriverPool/3.2"
        $poolClientTok = ""
        if (Get-Command Get-ServisHubClientToken -ErrorAction SilentlyContinue) {
            try { $poolClientTok = Get-ServisHubClientToken } catch {}
        }
        if (-not [string]::IsNullOrWhiteSpace($poolClientTok)) {
            $req.Headers.Add("X-ServisHub-Client-Token", $poolClientTok)
        }

        $reqBytes = [System.Text.Encoding]::UTF8.GetBytes($bodyJson)
        $req.ContentLength = $reqBytes.Length
        $reqStream = $req.GetRequestStream()
        $reqStream.Write($reqBytes, 0, $reqBytes.Length)
        $reqStream.Close()
        $reqStream = $null

        $resp = $req.GetResponse()
        $ctype = ""
        try { $ctype = [string]$resp.ContentType } catch {}
        if ($ctype -and ($ctype -match 'json')) {
            $resp.Close()
            $resp = $null
            return $false
        }

        $inStream = $resp.GetResponseStream()
        $outStream = [System.IO.File]::Create($localTar)
        $buffer = New-Object byte[] 65536
        $downloadedPoolBytes = [long]0
        $lastPoolLogBytes = [long]0
        $lastPoolLogSec = 0
        while (($read = $inStream.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $outStream.Write($buffer, 0, $read)
            $downloadedPoolBytes += [long]$read
            $elapsedPoolSec = [int]$swPool.Elapsed.TotalSeconds
            if ((($downloadedPoolBytes - $lastPoolLogBytes) -ge 104857600) -or (($elapsedPoolSec - $lastPoolLogSec) -ge 15)) {
                $lastPoolLogBytes = $downloadedPoolBytes
                $lastPoolLogSec = $elapsedPoolSec
                $dlPoolMb = [math]::Round($downloadedPoolBytes / 1MB, 1)
                $mbpsPool = if ($swPool.Elapsed.TotalSeconds -gt 0.2) { [math]::Round((($downloadedPoolBytes / 1MB) / $swPool.Elapsed.TotalSeconds) * 8.0, 1) } else { 0.0 }
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Driver Pool stream (${safeLbl}.tar): preuzeto $dlPoolMb MB (${mbpsPool} Mbps, ${elapsedPoolSec}s)..." -Level "INFO" -Component "NAS"
                }
                if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                    Send-IpcProgress -Progress 22 -Phase 2 -PhaseName "Drajveri" -SubPhase "Driver Pool ($dlPoolMb MB)" -StatusMessage "Preuzimanje ${safeLbl}.tar: $dlPoolMb MB (${mbpsPool} Mbps)..."
                }
            }
        }
        $outStream.Close()
        $outStream = $null
        $inStream.Close()
        $inStream = $null
        $resp.Close()
        $resp = $null
        $swPool.Stop()

        if (-not (Test-Path $localTar)) { return $false }
        $fi = Get-Item -Path $localTar -ErrorAction SilentlyContinue
        if (-not $fi -or $fi.Length -lt 512) { return $false }

        if (Get-Command Add-WisBenchmarkTransfer -ErrorAction SilentlyContinue) {
            try {
                Add-WisBenchmarkTransfer -Source "lan_hit" -Category "driver_pool" -Bytes ([long]$fi.Length) -DurationMs $swPool.Elapsed.TotalMilliseconds -ItemName "$safeLbl.tar" | Out-Null
            } catch {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Upozorenje pri upisu Driver Pool benchmark metrike za ${safeLbl}: $($_.Exception.Message)" -Level "WARN" -Component "NAS"
                }
            }
        }
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            $mbPool = [math]::Round(($fi.Length / 1MB), 2)
            Write-ServisLog "Preuzet jedinstveni Driver Pool bundle za $safeLbl (${mbPool} MB). Pokrecem instalaciju..." -Level "STEP" -Component "NAS"
        }

        if (-not $isTargetedMicroBundle -and $Global:WisDriverPoolFullDownloadedModels) {
            [void]$Global:WisDriverPoolFullDownloadedModels.Add($safeLbl)
        }
        if ($needOnlyHwids.Count -eq 0) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[IMP-117] Invoke-DriverPoolBundleInstall ($safeLbl): Device Manager je cist i GPU ima OEM/WHQL drajver — preskacem pnputil petlju za 0s." -Level "INFO" -Component "NAS"
            }
            return $true
        }

        $okInst = Install-DriverTarArchive -TarPath $localTar -CleanModel $safeLbl -ExtractRoot $localTemp -SourceLabel "ServiceHub Driver Pool" -TargetHwids $needOnlyHwids
        return [bool]$okInst
    } catch {
        $httpCode = 0
        try {
            $exWalk = $_.Exception
            while ($exWalk) {
                if ($exWalk.PSObject.Properties['Response'] -and $exWalk.Response) {
                    $httpCode = [int]$exWalk.Response.StatusCode
                    break
                }
                $exWalk = $exWalk.InnerException
            }
        } catch {}
        if ($httpCode -eq 404) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "ServiceHub Driver Pool trenutno nema paket za $safeLbl (HTTP 404). Prelazim na fallback izvore..." -Level "INFO" -Component "NAS"
            }
        } else {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Driver Pool upit za $safeLbl nije uspeo ($($_.Exception.Message)). Prelazim na fallback izvore..." -Level "INFO" -Component "NAS"
            }
        }
        return $false
    } finally {
        if ($reqStream) { try { $reqStream.Dispose() } catch {} }
        if ($outStream) { try { $outStream.Dispose() } catch {} }
        if ($inStream) { try { $inStream.Dispose() } catch {} }
        if ($resp) { try { $resp.Close() } catch {} }
        if ($localTemp -and (Test-Path $localTemp)) {
            Remove-Item -Path $localTemp -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

function Invoke-ModelDriversPreInstall {
    <#
    .SYNOPSIS
        Pre-instalacija kompletnih hardverskih drajvera za model racunara sa ServiceHub Driver Pool-a, NAS SMB ili ServiceHub HTTP kesa.
    .DESCRIPTION
        Prioritet 1: Jedinstveni deduplikovani ServiceHub Driver Pool (/api/drivers/pool/bundle).
        Prioritet 2: SMB deljenje \\<NasHost>\<Share>\Drivers\Harvested\Archives\<Model>.tar ili Models\<Model>\.
        Prioritet 3: ServiceHub HTTP model-pack (/api/drivers/model-pack/status i /download).
    #>
    [CmdletBinding()]
    param(
        [string]$ExistingUncShare = ""
    )

    try {
        if (Test-Path "C:\setup\model-drivers-preinstalled.flag" -ErrorAction SilentlyContinue) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-ModelDriversPreInstall: Pre-instalacija drajvera za model je vec izvrsena u ovoj sesiji (model-drivers-preinstalled.flag). Preskacem." -Level "INFO" -Component "NAS"
            }
            return
        }

        $nas = Get-ServisNasSettings
        if (-not $nas -or $nas.Enabled -ne "1" -or $nas.PreInstallDrivers -ne "1") {
            return
        }

        $cleanModel = Get-CleanComputerModel
        $isGenericModel = Test-IsGenericComputerModel -CleanModel $cleanModel
        $installedAny = $false
        $skipHttpModelFallback = $false

        $sysMfg = ""
        $sysRawModel = ""
        $sysSku = ""
        try {
            $csInfoPool = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
            if ($csInfoPool) {
                if ($csInfoPool.Manufacturer) { $sysMfg = $csInfoPool.Manufacturer.Trim() }
                if ($csInfoPool.Model) { $sysRawModel = ($csInfoPool.Model -replace '\s+', ' ').Trim() }
                if ($csInfoPool.PSObject.Properties['SystemSKUNumber'] -and $csInfoPool.SystemSKUNumber) { $sysSku = ([string]$csInfoPool.SystemSKUNumber).Trim() }
            }
        } catch {}

        # PRIORITET 0 (IMP-98): Rani, lagani P2 OEM prefetch poziv ka ServiceHub-u za podrzane modele (uklj. Surface Laptop 6/7)
        $poolHubUrl = ""
        if (Get-Command Get-WisUpdateHubEndpoint -ErrorAction SilentlyContinue) {
            $poolHubUrl = Get-WisUpdateHubEndpoint
        }
        if (-not [string]::IsNullOrWhiteSpace($poolHubUrl) -and -not $isGenericModel) {
            try {
                $prefetchModelArg = if (-not [string]::IsNullOrWhiteSpace($sysRawModel)) { $sysRawModel } else { $cleanModel }
                $null = Invoke-WisEarlyOemPrefetch -HubUrl $poolHubUrl -CleanModel $prefetchModelArg -Manufacturer $sysMfg -SystemSku $sysSku
            } catch {}
        }

        # PRIORITET 0B (IMP-113): Ciljana Need-Only provera preko Get-WisDevicesNeedingOemDrivers
        # Uredjaji sa ConfigManagerErrorCode == 0 i aktivnim oem*.inf su strogo zasticeni.
        $neededDevices = @(Get-WisDevicesNeedingOemDrivers)
        if ($neededDevices.Count -eq 0) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[IMP-113] Need-Only provera: 0 uredjaja zahteva OEM drajvere (svi kljucni uredjaji rade ispravno na aktivnim drajverima). Preskacem preuzimanje i instalaciju iz Driver Pool-a / NAS-a (0 MB transfera, 0 pnputil poziva)." -Level "INFO" -Component "NAS"
            }
            if (Get-Command Send-IpcLog -ErrorAction SilentlyContinue) {
                Send-IpcLog -Message "Need-Only drajver provera: svi ključni uređaji su već pokriveni OEM drajverima (0 MB prenosa)." -Level "INFO" -Tag "[Drivers]"
            }
            try {
                if (-not (Test-Path "C:\setup" -ErrorAction SilentlyContinue)) {
                    New-Item -Path "C:\setup" -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                }
                Set-Content -Path "C:\setup\model-drivers-preinstalled.flag" -Value "SKIPPED_CLEAN" -Encoding ASCII -Force -ErrorAction SilentlyContinue
            } catch {}
            return
        }

        $missingHwidsPass1 = @($neededDevices | ForEach-Object {
            @($_.HardwareID | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) -and ([string]$_ -match '^(?i)(PCI|USB|ACPI|HDAUDIO|INTELAUDIO|BTH|BTHLE|HID|SD|DISPLAY)\\') })
        } | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
        if ($missingHwidsPass1.Count -eq 0) {
            $missingHwidsPass1 = @($neededDevices | ForEach-Object { @($_.HardwareID) } | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
        }

        $errDevCnt = @($neededDevices | Where-Object { $_.IsError }).Count
        $inboxDevCnt = $neededDevices.Count - $errDevCnt
        $sampleNames = (@($neededDevices | Select-Object -First 4 | ForEach-Object { "$($_.Name) [$($_.NeedReason)]" }) -join "; ")
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "[IMP-113] Need-Only provera: pronađeno $($neededDevices.Count) uredjaja kojima fali OEM drajver (Greske=$errDevCnt, GenerickiInbox=$inboxDevCnt, HWID=$($missingHwidsPass1.Count)): $sampleNames" -Level "INFO" -Component "NAS"
        }

        # PRIORITET 1: Ciljani ServiceHub Driver Pool (/api/drivers/pool/bundle) ISKLJUCIVO sa -MissingHwids + 2. prolaz za kaskadne child uredjaje
        if (-not [string]::IsNullOrWhiteSpace($poolHubUrl) -and $missingHwidsPass1.Count -gt 0) {
            $poolTargetModel = if ($isGenericModel) { "" } else { $cleanModel }
            try {
                if (Invoke-DriverPoolBundleInstall -HubUrl $poolHubUrl -CleanModel $poolTargetModel -Manufacturer $sysMfg -SystemSku $sysSku -MissingHwids $missingHwidsPass1) {
                    $installedAny = $true

                    # IMP-113: Kratak 2. prolaz (~3s pauza) za novootkrivene kaskadne child uredjaje (npr. I2C/SPI/bus -> touchpad/audio/sensor)
                    Start-Sleep -Seconds 3
                    $neededPass2 = @(Get-WisDevicesNeedingOemDrivers)
                    if ($neededPass2.Count -gt 0) {
                        $pass1Set = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
                        foreach ($h1 in $missingHwidsPass1) { [void]$pass1Set.Add($h1) }
                        $newChildHwids = @($neededPass2 | ForEach-Object {
                            @($_.HardwareID | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) -and (-not $pass1Set.Contains([string]$_)) })
                        } | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)

                        if ($newChildHwids.Count -gt 0) {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "[IMP-113] 2. prolaz (kaskadni child uredjaji posle 3s pauze): detektovano $($newChildHwids.Count) novih HWID-ova ($($neededPass2.Count) uredjaja). Saljem ciljani -MissingHwids zahtev..." -Level "INFO" -Component "NAS"
                            }
                            $null = Invoke-DriverPoolBundleInstall -HubUrl $poolHubUrl -CleanModel $poolTargetModel -Manufacturer $sysMfg -SystemSku $sysSku -MissingHwids $newChildHwids
                        }
                    }
                }
            } catch {}
        }

        if ($isGenericModel) {
            if ($installedAny) {
                try {
                    if (-not (Test-Path "C:\setup" -ErrorAction SilentlyContinue)) {
                        New-Item -Path "C:\setup" -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                    }
                    Set-Content -Path "C:\setup\model-drivers-preinstalled.flag" -Value "DONE" -Encoding ASCII -Force -ErrorAction SilentlyContinue
                } catch {}
                return
            }
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-ModelDriversPreInstall: Detektovan genericki model ($cleanModel) - preskacem deljeni <Model>.tar paket radi izbegavanja mesanja drajvera razlicitih ploca." -Level "INFO" -Component "NAS"
            }
            return
        }

        $uncShare = $null
        $ownsSmbSession = $false

        if (-not $installedAny) {
        if (-not [string]::IsNullOrWhiteSpace($ExistingUncShare) -and (Test-Path $ExistingUncShare -ErrorAction SilentlyContinue)) {
            $uncShare = $ExistingUncShare
            $ownsSmbSession = $false
        } elseif (-not [string]::IsNullOrWhiteSpace($nas.NasHost) -and (Test-NasHostOnline -NasHost $nas.NasHost)) {
            $smbCtx = Connect-ServisNasUpdatesShare -Subfolder "Drivers"
            if ($smbCtx -and $smbCtx.Connected -and -not [string]::IsNullOrWhiteSpace($smbCtx.UncShare)) {
                $uncShare = $smbCtx.UncShare
                $ownsSmbSession = $true
            } elseif (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-ModelDriversPreInstall: Nije moguce mapirati SMB share na NAS serveru $($nas.NasHost). Provericu ServiceHub HTTP fallback..." -Level "WARN" -Component "NAS"
            }
            } else {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-ModelDriversPreInstall: NAS SMB ($($nas.NasHost)) nije dostupan. Provericu ServiceHub HTTP fallback..." -Level "INFO" -Component "NAS"
                }
            }
        }

        if ($uncShare) {
            try {
                try {
                    $tarArchive = Join-Path $uncShare "Drivers\Harvested\Archives\$cleanModel.tar"

                    if (Test-Path $tarArchive -ErrorAction SilentlyContinue) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Pronadjena optimizovana arhiva drajvera za model $cleanModel na NAS-u ($cleanModel.tar). Preuzimam single-stream paket..." -Level "STEP" -Component "NAS"
                        }
                        if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                            Show-ServisDashboard -LiveStatus "Preuzimam optimizovani single-stream paket drajvera ($cleanModel.tar)..." -SubLogs @(
                                "Model: $cleanModel",
                                "Izvor: $tarArchive",
                                "Metoda: Windows tar.exe ekstrakcija (NVMe ubrzanje)"
                            )
                        }

                        $localTemp = Join-Path $env:TEMP ("WIS_Drivers_" + [Guid]::NewGuid().ToString().Substring(0,8))
                        try {
                            if (-not (Test-Path $localTemp)) {
                                New-Item -Path $localTemp -ItemType Directory -Force | Out-Null
                            }
                            $localTar = Join-Path $localTemp "$cleanModel.tar"
                            $swTar = [System.Diagnostics.Stopwatch]::StartNew()
                            $srcTarInfo = Get-Item -LiteralPath $tarArchive -ErrorAction Stop
                            $totalTarBytes = [long]$srcTarInfo.Length
                            $totalTarMb = [Math]::Round($totalTarBytes / 1MB, 1)
                            $tarBuf = New-Object byte[] 4194304
                            $inTarFs = $null
                            $outTarFs = $null
                            $tarCopyOk = $false
                            $copiedTarBytes = [long]0
                            $lastTarIpcSec = -15
                            $lastTarLogSec = 0
                            try {
                                $inTarFs = [System.IO.File]::OpenRead($tarArchive)
                                $outTarFs = [System.IO.File]::Create($localTar)
                                while (($tarRead = $inTarFs.Read($tarBuf, 0, $tarBuf.Length)) -gt 0) {
                                    $outTarFs.Write($tarBuf, 0, $tarRead)
                                    $copiedTarBytes += [long]$tarRead

                                    $elapsedTarSec = [int]$swTar.Elapsed.TotalSeconds
                                    if (($elapsedTarSec - $lastTarIpcSec) -ge 15) {
                                        $lastTarIpcSec = $elapsedTarSec
                                        $pctTar = if ($totalTarBytes -gt 0) { [int][Math]::Min(100, [Math]::Round(([double]$copiedTarBytes / [double]$totalTarBytes) * 100.0)) } else { 100 }
                                        $copiedTarMb = [Math]::Round($copiedTarBytes / 1MB, 1)
                                        $mbPerSecTar = if ($swTar.Elapsed.TotalSeconds -gt 0.2) { ([double]$copiedTarBytes / 1MB) / $swTar.Elapsed.TotalSeconds } else { 0.0 }
                                        $mbpsTar = [Math]::Round($mbPerSecTar * 8.0, 1)
                                        $progTar = [int][Math]::Min(30, 22 + [Math]::Round(([double]$pctTar / 100.0) * 8.0))
                                        $tarMsg = "Preuzimam paket drajvera ${cleanModel}.tar sa NAS-a ($copiedTarMb / $totalTarMb MB, ${mbpsTar} Mbps)..."
                                        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                                            Send-IpcProgress -Progress $progTar -Phase 2 -PhaseName "Drajveri" -SubPhase "Preuzimanje $cleanModel.tar ($pctTar%)" -StatusMessage $tarMsg
                                        }
                                        if (($elapsedTarSec - $lastTarLogSec) -ge 60) {
                                            $lastTarLogSec = $elapsedTarSec
                                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                                Write-ServisLog "Preuzimanje ${cleanModel}.tar sa NAS-a: $pctTar% ($copiedTarMb / $totalTarMb MB, ${mbpsTar} Mbps, ${elapsedTarSec}s)." -Level "INFO" -Component "NAS"
                                            }
                                        }
                                    }
                                }
                                $outTarFs.Flush()
                                $tarCopyOk = $true
                            } finally {
                                if ($outTarFs) { try { $outTarFs.Dispose() } catch {} }
                                if ($inTarFs) { try { $inTarFs.Dispose() } catch {} }
                                if ((-not $tarCopyOk) -and $localTar -and (Test-Path -LiteralPath $localTar -ErrorAction SilentlyContinue)) {
                                    Remove-Item -LiteralPath $localTar -Force -ErrorAction SilentlyContinue
                                }
                            }
                            $swTar.Stop()
                            $tarSizeBytes = if (Test-Path $localTar) { [long](Get-Item $localTar).Length } else { [long]0 }
                            if (Get-Command Add-WisBenchmarkTransfer -ErrorAction SilentlyContinue) {
                                try {
                                    Add-WisBenchmarkTransfer -Source "lan_hit" -Category "model_pack" -Bytes $tarSizeBytes -DurationMs $swTar.Elapsed.TotalMilliseconds -ItemName "$cleanModel.tar" | Out-Null
                                } catch {
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "Upozorenje pri upisu model_pack benchmark metrike za ${cleanModel}: $($_.Exception.Message)" -Level "WARN" -Component "NAS"
                                    }
                                }
                            }
                            if (Install-DriverTarArchive -TarPath $localTar -CleanModel $cleanModel -ExtractRoot $localTemp -SourceLabel "NAS SMB" -TargetHwids $missingHwidsPass1) {
                                $installedAny = $true
                            }
                        } catch {
                            if ($_.Exception.Message -match 'Bezbednosna blokada') {
                                $skipHttpModelFallback = $true
                            }
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "UPOZORENJE: Preuzimanje ili raspakivanje drajvera iz arhive $cleanModel.tar nije uspelo ($($_.Exception.Message)). Prelazim na stablo foldera..." -Level "WARN" -Component "NAS"
                            }
                        } finally {
                            if ($localTemp -and (Test-Path $localTemp)) {
                                Remove-Item -Path $localTemp -Recurse -Force -ErrorAction SilentlyContinue
                            }
                        }
                    }

                    if (-not $installedAny) {
                        $modelRelCandidates = @("Drivers\Harvested\Models\$cleanModel")
                        if (-not [string]::IsNullOrWhiteSpace($nas.DriversSubDir) -and $nas.DriversSubDir.Trim() -ne "Drivers") {
                            $modelRelCandidates += (Join-Path $nas.DriversSubDir.Trim() $cleanModel)
                        } else {
                            $modelRelCandidates += "Drivers\$cleanModel"
                        }

                        $modelDir = $null
                        $infFiles = @()
                        foreach ($relCand in ($modelRelCandidates | Select-Object -Unique)) {
                            $candDir = Join-Path $uncShare $relCand
                            if (Test-Path $candDir -ErrorAction SilentlyContinue) {
                                $candInfs = @(Get-ChildItem -Path $candDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue)
                                if ($candInfs.Count -gt 0) {
                                    $modelDir = $candDir
                                    $infFiles = $candInfs
                                    break
                                }
                                if (-not $modelDir) { $modelDir = $candDir }
                            }
                        }
                        if (-not $modelDir) {
                            $modelDir = Join-Path $uncShare "Drivers\Harvested\Models\$cleanModel"
                        }

                        if (Test-Path $modelDir -ErrorAction SilentlyContinue) {
                            if ($infFiles.Count -gt 0) {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Pronadjen paket drajvera za model $cleanModel na NAS-u ($($infFiles.Count) .inf fajlova). Pokrecem pnputil..." -Level "STEP" -Component "NAS"
                                }
                                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                                    Show-ServisDashboard -LiveStatus "Pre-instaliram $($infFiles.Count) drajvera sa NAS-a za model $cleanModel..." -SubLogs @(
                                        "Model: $cleanModel",
                                        "Izvor: $modelDir",
                                        "Ukupno paketa: $($infFiles.Count) .inf"
                                    )
                                }

                                $null = Invoke-SafePnpUtilAddDriver -Path $modelDir -ModelName $cleanModel

                                if (Get-Command Add-WisBenchmarkTransfer -ErrorAction SilentlyContinue) {
                                    $dirBytes = [long]0
                                    try {
                                        $dirBytes = [long]((Get-ChildItem -Path $modelDir -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum)
                                    } catch {}
                                    Add-WisBenchmarkTransfer -Source "lan_hit" -Category "model_pack" -Bytes $dirBytes -DurationMs 0 -ItemName $cleanModel | Out-Null
                                }

                                Start-Sleep -Seconds 3

                                $unresolvedDevs = @()
                                try {
                                    if (Get-Command Get-PnpDevice -ErrorAction SilentlyContinue) {
                                        $unresolvedDevs = @(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
                                            $_.ConfigManagerErrorCode -ne 0 -and
                                            $_.ConfigManagerErrorCode -notin @(14, 22, 45) -and
                                            $_.Class -notin @('Printer', 'PrintQueue', 'SoftwareDevice') -and
                                            $_.InstanceId -notmatch '^(ROOT|SWD)\\'
                                        })
                                    }
                                } catch {}

                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Pre-instalacija drajvera za model $cleanModel sa NAS-a uspesno izvrsena. Preostalo neprepoznatih uredjaja: $($unresolvedDevs.Count)." -Level "SUCCESS" -Component "NAS"
                                }
                                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                                    Show-ServisDashboard -LiveStatus "[OK] Drajveri za $cleanModel uspesno instalirani sa NAS-a"
                                }
                                $installedAny = $true
                            } else {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Direktorijum za model $cleanModel na NAS-u ($modelDir) ne sadrzi .inf fajlove." -Level "DEBUG" -Component "NAS"
                                }
                            }
                        } else {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "Lokalni paket drajvera za model $cleanModel ne postoji na NAS-u ($modelDir)." -Level "INFO" -Component "NAS"
                            }
                        }
                    }
                } catch {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "UPOZORENJE: Pre-instalacija drajvera sa NAS servera nije uspela ($($_.Exception.Message)). Nastavljam sa standardnim tokom..." -Level "WARN" -Component "NAS"
                    }
                    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                        Show-ServisDashboard -LiveStatus "Upozorenje: Pre-instalacija drajvera sa NAS-a nije uspela, nastavljam..."
                    }
                }
            } finally {
                if ($ownsSmbSession -and $uncShare) {
                    Disconnect-ServisNasUpdatesShare -UncShare $uncShare
                }
            }
        }

        # ServiceHub HTTP fallback za <Model>.tar kada SMB nije dostupan ili nema paketa na SMB-u
        if (-not $installedAny -and -not $skipHttpModelFallback) {
            $hubUrl = Get-WisUpdateHubEndpoint
            if ($hubUrl) {
                $escapedModel = [System.Uri]::EscapeDataString($cleanModel)
                $statusUri = "$hubUrl/api/drivers/model-pack/status?model=$escapedModel"
                try {
                    $packStatus = Invoke-RestMethod -Uri $statusUri -Method Get -TimeoutSec 10 -ErrorAction Stop
                    if ($packStatus -and $packStatus.available) {
                        $dlUri = "$hubUrl/api/drivers/model-pack/download?model=$escapedModel"
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "ServiceHub poseduje <Model>.tar paket drajvera za $cleanModel ($($packStatus.size_mb) MB). Preuzimam preko HTTP-a..." -Level "STEP" -Component "NAS"
                        }
                        if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                            Show-ServisDashboard -LiveStatus "Preuzimam paket drajvera ($cleanModel.tar) sa ServiceHub-a..."
                        }

                        $localHttpTemp = Join-Path $env:TEMP ("WIS_HubDrivers_" + [Guid]::NewGuid().ToString().Substring(0,8))
                        try {
                            New-Item -Path $localHttpTemp -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                            $localHttpTar = Join-Path $localHttpTemp "$cleanModel.tar"
                            if (Receive-UpdateFileFromUrl -Url $dlUri -DestinationPath $localHttpTar -TimeoutMs 600000 -MinBytes 512) {
                                if (Install-DriverTarArchive -TarPath $localHttpTar -CleanModel $cleanModel -ExtractRoot $localHttpTemp -SourceLabel "ServiceHub HTTP" -TargetHwids $missingHwidsPass1) {
                                    $installedAny = $true
                                }
                            } else {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Neuspelo preuzimanje paketa $cleanModel.tar sa ServiceHub-a." -Level "WARN" -Component "NAS"
                                }
                            }
                        } finally {
                            if ($localHttpTemp -and (Test-Path $localHttpTemp)) {
                                Remove-Item -Path $localHttpTemp -Recurse -Force -ErrorAction SilentlyContinue
                            }
                        }
                    }
                } catch {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "ServiceHub HTTP model-pack provera za $cleanModel nije uspela ($($_.Exception.Message))." -Level "INFO" -Component "NAS"
                    }
                }
            }
        }

        if ($installedAny) {
            try {
                if (-not (Test-Path "C:\setup" -ErrorAction SilentlyContinue)) {
                    New-Item -Path "C:\setup" -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                }
                Set-Content -Path "C:\setup\model-drivers-preinstalled.flag" -Value "DONE" -Encoding ASCII -Force -ErrorAction SilentlyContinue
            } catch {}
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Upozorenje tokom NAS pre-instalacije drajvera: $($_.Exception.Message)" -Level "WARN" -Component "NAS"
        }
    }
}

function Get-WisUpdateHubEndpoint {
    <#
    .SYNOPSIS
        Pronalazi aktivnu HTTP adresu Centralnog ServisHub servera.
    #>
    [CmdletBinding()]
    param()

    if ($Global:ServisHubUrl -and -not [string]::IsNullOrWhiteSpace($Global:ServisHubUrl)) {
        return $Global:ServisHubUrl.TrimEnd('/')
    }

    if (Get-Command Get-ServisHubEndpoint -ErrorAction SilentlyContinue) {
        try {
            $ep = Get-ServisHubEndpoint
            if ($ep -and -not [string]::IsNullOrWhiteSpace($ep)) {
                return $ep.TrimEnd('/')
            }
        } catch {}
    }

    $iniCandidates = @(
        "C:\setup\Wifi-Servis.ini",
        "C:\Windows\Setup\Scripts\Wifi-Servis.ini",
        (Join-Path $PSScriptRoot "Wifi-Servis.ini"),
        (Join-Path (Split-Path $PSScriptRoot -Parent) "Wifi-Servis.ini"),
        (Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) "Wifi-Servis.ini")
    )
    foreach ($iniPath in $iniCandidates) {
        if ($iniPath -and (Test-Path $iniPath -ErrorAction SilentlyContinue)) {
            try {
                $content = Get-Content -Path $iniPath -Raw -ErrorAction SilentlyContinue
                if ($content -match '(?mi)^\s*\[ServisHub\]([\s\S]*?)(?:^\s*\[|\Z)') {
                    $sec = $matches[1]
                    if ($sec -match '(?mi)^\s*(?:HubUrl|Url|Endpoint)\s*=\s*([^\r\n#;]+)') {
                        $rawUrl = $matches[1].Trim().TrimEnd('/')
                        if ($rawUrl -match '^https?://') {
                            return $rawUrl
                        }
                    }
                    $hostName = if ($sec -match '(?mi)^\s*ServerHost\s*=\s*([^\r\n#;]+)') { $matches[1].Trim() } else { "" }
                    $port = if ($sec -match '(?mi)^\s*ServerPort\s*=\s*([0-9]+)') { [int]$matches[1].Trim() } else { 8080 }
                    $firstHost = ($hostName -split ',')[0].Trim()
                    if ($firstHost -and $firstHost -ne "auto") {
                        return "http://${firstHost}:${port}"
                    }
                }
            } catch {}
        }
    }

    try {
        $nas = Get-ServisNasSettings
        if ($nas -and -not [string]::IsNullOrWhiteSpace($nas.NasHost)) {
            return "http://$($nas.NasHost):8080"
        }
    } catch {}

    return $null
}

function Get-UpdateKbArticleId {
    <#
    .SYNOPSIS
        Izvlaci normalizovani KB identifikator (npr. KB5053598) iz WUA update objekta.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $false)]
        $UpdateItem
    )

    if (-not $UpdateItem) { return $null }

    try {
        if ($UpdateItem.KBArticleIDs -and $UpdateItem.KBArticleIDs.Count -gt 0) {
            foreach ($kbRaw in $UpdateItem.KBArticleIDs) {
                $clean = ([string]$kbRaw).Trim().ToUpper()
                if ($clean -match '^KB\d{5,8}$') {
                    return $clean
                }
                if ($clean -match '^\d{5,8}$') {
                    return "KB$clean"
                }
            }
        }
    } catch {}

    try {
        $titleStr = [string]$UpdateItem.Title
        $m = [regex]::Match($titleStr, '(?i)\b(KB\d{5,8})\b')
        if ($m.Success) {
            return $m.Groups[1].Value.ToUpper()
        }
    } catch {}

    return $null
}

function Install-LocalUpdatePackageFile {
    <#
    .SYNOPSIS
        Tiho instalira lokalni .msu (wusa.exe) ili .cab (dism.exe) paket zakrpe.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$PackagePath,

        [Parameter(Mandatory = $false)]
        [string]$DisplayName = ""
    )

    $label = if ([string]::IsNullOrWhiteSpace($DisplayName)) { Split-Path $PackagePath -Leaf } else { $DisplayName }
    if (-not (Test-Path $PackagePath -ErrorAction SilentlyContinue)) {
        return @{ Success = $false; ExitCode = -1; RebootRequired = $false }
    }

    $ext = ([System.IO.Path]::GetExtension($PackagePath)).ToLower()
    $pkgSizeLabel = ""
    try {
        $pkgItem = Get-Item -LiteralPath $PackagePath -ErrorAction SilentlyContinue
        if ($pkgItem) {
            $invCulture = [System.Globalization.CultureInfo]::InvariantCulture
            if ($pkgItem.Length -ge 1GB) {
                $pkgSizeLabel = ($pkgItem.Length / 1GB).ToString("0.00", $invCulture) + " GB"
            } elseif ($pkgItem.Length -ge 1MB) {
                $pkgSizeLabel = [Math]::Max(1, [Math]::Round($pkgItem.Length / 1MB)).ToString($invCulture) + " MB"
            } else {
                $pkgSizeLabel = [Math]::Max(1, [Math]::Round($pkgItem.Length / 1KB)).ToString($invCulture) + " KB"
            }
        }
    } catch {}
    $sizePrefix = if (-not [string]::IsNullOrWhiteSpace($pkgSizeLabel)) { "$pkgSizeLabel, " } else { "" }

    $proc = $null
    $timeoutSeconds = 2400
    try {
        if ($ext -eq ".msu") {
            $proc = Start-Process -FilePath "wusa.exe" -ArgumentList "`"$PackagePath`" /quiet /norestart" -PassThru -ErrorAction Stop
        } elseif ($ext -eq ".cab") {
            $proc = Start-Process -FilePath "dism.exe" -ArgumentList "/Online /Add-Package /PackagePath:`"$PackagePath`" /Quiet /NoRestart" -PassThru -ErrorAction Stop
        } else {
            return @{ Success = $false; ExitCode = -2; RebootRequired = $false }
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Install-LocalUpdatePackageFile: Greska pri pokretanju instalacije paketa $label ($($_.Exception.Message))." -Level "WARN" -Component "NAS"
        }
        return @{ Success = $false; ExitCode = -3; RebootRequired = $false }
    }

    if ($proc) {
        $swPkg = [System.Diagnostics.Stopwatch]::StartNew()
        $lastIpcSec = -20
        $lastLogSec = 0
        $timedOutPkg = $false
        while (-not $proc.WaitForExit(1000)) {
            $elapsedSec = [int]$swPkg.Elapsed.TotalSeconds
            if ($elapsedSec -ge $timeoutSeconds) {
                $timedOutPkg = $true
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Install-LocalUpdatePackageFile: Paket $label (${sizePrefix}${elapsedSec}s) prekoracio zastitni timeout (${timeoutSeconds}s). Prekidam proces (/T /F)." -Level "WARN" -Component "NAS"
                }
                try { & taskkill.exe /PID $($proc.Id) /T /F >$null 2>&1 } catch {}
                break
            }
            if (($elapsedSec - $lastIpcSec) -ge 20) {
                $lastIpcSec = $elapsedSec
                $pkgStatusMsg = "Instaliram lokalni paket $label (${sizePrefix}${elapsedSec}s)..."
                if (Get-Command Send-IpcStatus -ErrorAction SilentlyContinue) {
                    Send-IpcStatus -SubPhase "Instalacija paketa (${elapsedSec}s)" -StatusMessage $pkgStatusMsg
                }
                $parsedProg = 0
                if (($null -ne $Global:CurrentProgress) -and [int]::TryParse([string]$Global:CurrentProgress, [ref]$parsedProg)) {
                    $safeProg = [Math]::Max(0, [Math]::Min(99, $parsedProg))
                    if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                        $curPhase = 0
                        if (($null -ne $Global:CurrentPhase) -and [int]::TryParse([string]$Global:CurrentPhase, [ref]$curPhase) -and $curPhase -lt 0) {
                            $curPhase = 0
                        }
                        Send-IpcProgress -Progress $safeProg -Phase $curPhase -SubPhase "Instalacija paketa (${elapsedSec}s)" -StatusMessage $pkgStatusMsg
                    }
                }
            }
            if (($elapsedSec - $lastLogSec) -ge 60) {
                $lastLogSec = $elapsedSec
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Install-LocalUpdatePackageFile: Paket $label (${sizePrefix}proteklo ${elapsedSec}s) jos uvek se instalira..." -Level "INFO" -Component "NAS"
                }
            }
        }
        if ($timedOutPkg) {
            return @{ Success = $false; ExitCode = -4; RebootRequired = $false }
        }
        $proc.WaitForExit()
    }

    $exitCode = if ($proc) { [int]$proc.ExitCode } else { -1 }
    # 0 = Uspeh, 3010 = Uspeh (potreban restart), 2359302 = Vec instaliran (0x00240006)
    if ($exitCode -eq 0 -or $exitCode -eq 3010 -or $exitCode -eq 2359302) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Paket $label uspesno primenjen (Exit kod: $exitCode)." -Level "SUCCESS" -Component "NAS"
        }
        return @{
            Success        = $true
            ExitCode       = $exitCode
            RebootRequired = ($exitCode -eq 3010)
        }
    }

    if ($exitCode -eq -2145116147) {
        $needAnotherMsg = "Paket $label nije mogao biti instaliran (Exit kod: -2145116147 / 0x8024200d WU_E_UH_NEEDANOTHERDOWNLOAD) — nedostaje prateći SSU ili checkpoint paket na NAS-u."
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog $needAnotherMsg -Level "WARN" -Component "NAS"
        }
        if (Get-Command Send-IpcLog -ErrorAction SilentlyContinue) {
            Send-IpcLog -Message $needAnotherMsg -Level "WARN" -Tag "[NAS]" -SkipFileLog
        }
        return @{ Success = $false; ExitCode = $exitCode; RebootRequired = $false; ErrorHex = "0x8024200d" }
    }

    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "Paket $label zavrsio sa exit kodom: $exitCode." -Level "WARN" -Component "NAS"
    }
    return @{ Success = $false; ExitCode = $exitCode; RebootRequired = $false }
}

function Receive-UpdateFileFromUrl {
    <#
    .SYNOPSIS
        Preuzima fajl preko HTTP/HTTPS pomocu stream bafera uz proveru minimalne velicine.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Url,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath,

        [int]$TimeoutMs = 180000,
        [long]$MinBytes = 65536
    )

    try {
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls12
    } catch {}

    $tmpPath = "$DestinationPath.tmp"
    $resp = $null
    $inStream = $null
    $outStream = $null
    $swDl = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        $parentDir = Split-Path $DestinationPath -Parent
        if ($parentDir -and -not (Test-Path $parentDir)) {
            New-Item -Path $parentDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
        }

        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Method = "GET"
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $req.UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

        $resp = $req.GetResponse()
        $inStream = $resp.GetResponseStream()
        $outStream = [System.IO.File]::Create($tmpPath)
        $buffer = New-Object byte[] 65536
        $dlStreamBytes = [long]0
        $lastDlLogBytes = [long]0
        $lastDlLogSec = 0
        $dlLeaf = Split-Path $DestinationPath -Leaf
        while (($read = $inStream.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $outStream.Write($buffer, 0, $read)
            $dlStreamBytes += [long]$read
            $elapsedDlSec = [int]$swDl.Elapsed.TotalSeconds
            if ((($dlStreamBytes - $lastDlLogBytes) -ge 104857600) -or (($elapsedDlSec - $lastDlLogSec) -ge 15)) {
                $lastDlLogBytes = $dlStreamBytes
                $lastDlLogSec = $elapsedDlSec
                $dlStreamMb = [math]::Round($dlStreamBytes / 1MB, 1)
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "HTTP stream preuzimanje ($dlLeaf): $dlStreamMb MB (${elapsedDlSec}s)..." -Level "INFO" -Component "NAS"
                }
            }
        }
        $outStream.Close()
        $outStream = $null
        $inStream.Close()
        $inStream = $null
        $resp.Close()
        $resp = $null
        $swDl.Stop()

        if (-not (Test-Path $tmpPath)) { return $false }
        $fi = Get-Item -Path $tmpPath -ErrorAction SilentlyContinue
        if (-not $fi -or $fi.Length -lt $MinBytes) {
            Remove-Item -Path $tmpPath -Force -ErrorAction SilentlyContinue
            return $false
        }

        $dlBytes = [long]$fi.Length
        if (Test-Path $DestinationPath) {
            Remove-Item -Path $DestinationPath -Force -ErrorAction SilentlyContinue
        }
        Move-Item -Path $tmpPath -Destination $DestinationPath -Force -ErrorAction Stop
        if (Get-Command Add-WisBenchmarkTransfer -ErrorAction SilentlyContinue) {
            $bmSource = if ($Url -match '(?i)(catalog\.update\.microsoft\.com|windowsupdate\.com)') { "wan_miss" } else { "lan_hit" }
            $bmCat = if ($DestinationPath -match '(?i)\.tar$') { "model_pack" } else { "update" }
            Add-WisBenchmarkTransfer -Source $bmSource -Category $bmCat -Bytes $dlBytes -DurationMs $swDl.Elapsed.TotalMilliseconds -ItemName (Split-Path $DestinationPath -Leaf) | Out-Null
        }
        return $true
    } catch {
        return $false
    } finally {
        if ($outStream) { try { $outStream.Dispose() } catch {} }
        if ($inStream) { try { $inStream.Dispose() } catch {} }
        if ($resp) { try { $resp.Close() } catch {} }
        if (Test-Path $tmpPath) { Remove-Item -Path $tmpPath -Force -ErrorAction SilentlyContinue }
    }
}

function Get-CurrentWindowsBuildNumber {
    <#
    .SYNOPSIS
        Vraca trenutni Windows OS Build broj (npr. '26100', '22631', '22621', '22000').
    #>
    [CmdletBinding()]
    param()

    try {
        $reg = Get-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion" -ErrorAction SilentlyContinue
        if ($reg -and $reg.CurrentBuildNumber) {
            return ([string]$reg.CurrentBuildNumber).Trim()
        }
        if ($reg -and $reg.CurrentBuild) {
            return ([string]$reg.CurrentBuild).Trim()
        }
    } catch {}

    try {
        $os = Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction SilentlyContinue
        if ($os -and $os.BuildNumber) {
            return ([string]$os.BuildNumber).Trim()
        }
    } catch {}

    return ""
}

function Test-UpdatePackageBuildCompatible {
    <#
    .SYNOPSIS
        Proverava da li je .msu/.cab paket zakrpe kompatibilan sa trenutnim Windows 11 OSBuild brojem.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $false)]
        [string]$CurrentBuild = "",

        [Parameter(Mandatory = $false)]
        [string]$PackageName = "",

        [Parameter(Mandatory = $false)]
        [string]$PackageOsBuild = ""
    )

    if ([string]::IsNullOrWhiteSpace($CurrentBuild)) { return $true }
    $normCur = $CurrentBuild.Trim()
    $versionMap = @{
        "21H2" = "22000"
        "22H2" = "22621"
        "23H2" = "22631"
        "24H2" = "26100"
        "25H2" = "26200"
    }

    if (-not [string]::IsNullOrWhiteSpace($PackageOsBuild)) {
        $normPkg = $PackageOsBuild.Trim().ToUpper()
        if ($versionMap.ContainsKey($normPkg)) { $normPkg = $versionMap[$normPkg] }
        return ($normPkg -eq $normCur)
    }

    if ([string]::IsNullOrWhiteSpace($PackageName)) { return $true }
    $upper = $PackageName.ToUpper()
    if ($upper -match '(?<![A-Z0-9])(21H2|22H2|23H2|24H2|25H2)(?![A-Z0-9])') {
        return ($versionMap[$matches[1]] -eq $normCur)
    }
    if ($upper -match '(?<!KB)(?<!\d)(26200|26100|22631|22621|22000)(?!\d)') {
        return ($matches[1] -eq $normCur)
    }

    return $true
}

function Get-ServisHubClientToken {
    <#
    .SYNOPSIS
        Cita klijentski ServiceHub token iz okruzenja ($env:SERVIS_HUB_CLIENT_TOKEN) ili [ServisHub] ClientToken u Wifi-Servis.ini.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $false)]
        [string]$ReferenceFilePath = "",
        [Parameter(Mandatory = $false)]
        [string[]]$ExtraIniPaths = @()
    )

    $clientTok = $env:SERVIS_HUB_CLIENT_TOKEN
    if (-not [string]::IsNullOrWhiteSpace($clientTok)) {
        return $clientTok.Trim()
    }

    $iniCandidates = New-Object System.Collections.Generic.List[string]
    [void]$iniCandidates.Add("C:\setup\Wifi-Servis.ini")
    [void]$iniCandidates.Add("C:\setup\Skripte\Wifi-Servis.ini")
    [void]$iniCandidates.Add("C:\setup\Skripte\WIS.UI\Wifi-Servis.ini")
    if (-not [string]::IsNullOrWhiteSpace($ReferenceFilePath)) {
        $refParent = Split-Path -Path $ReferenceFilePath -Parent -ErrorAction SilentlyContinue
        if (-not [string]::IsNullOrWhiteSpace($refParent)) {
            [void]$iniCandidates.Add((Join-Path $refParent "Wifi-Servis.ini"))
        }
    }
    [void]$iniCandidates.Add("C:\Windows\Setup\Scripts\Wifi-Servis.ini")
    if ($PSScriptRoot) {
        [void]$iniCandidates.Add((Join-Path $PSScriptRoot "Wifi-Servis.ini"))
        $modParent = Split-Path -Path $PSScriptRoot -Parent -ErrorAction SilentlyContinue
        if ($modParent) {
            [void]$iniCandidates.Add((Join-Path $modParent "Wifi-Servis.ini"))
            [void]$iniCandidates.Add((Join-Path $modParent "WIS.UI\Wifi-Servis.ini"))
            $modGrandParent = Split-Path -Path $modParent -Parent -ErrorAction SilentlyContinue
            if ($modGrandParent) {
                [void]$iniCandidates.Add((Join-Path $modGrandParent "Wifi-Servis.ini"))
            }
        }
    }
    foreach ($ep in @($ExtraIniPaths)) {
        if (-not [string]::IsNullOrWhiteSpace($ep)) {
            [void]$iniCandidates.Add($ep)
        }
    }
    try {
        foreach ($d in (Get-PSDrive -PSProvider FileSystem -ErrorAction SilentlyContinue)) {
            [void]$iniCandidates.Add((Join-Path "$($d.Root)" "Wifi-Servis.ini"))
            [void]$iniCandidates.Add((Join-Path "$($d.Root)" "Skripte\Wifi-Servis.ini"))
        }
    } catch {}

    foreach ($iniCand in ($iniCandidates | Select-Object -Unique)) {
        if (-not [string]::IsNullOrWhiteSpace($iniCand) -and (Test-Path -LiteralPath $iniCand -ErrorAction SilentlyContinue)) {
            $inHubSec = $false
            foreach ($ln in (Get-Content -LiteralPath $iniCand -ErrorAction SilentlyContinue)) {
                $tln = ([string]$ln).Trim()
                if ($tln -match '^\[(.+)\]$') {
                    $secName = $matches[1].Trim().ToLowerInvariant()
                    $inHubSec = ($secName -in @('servishub', 'gdsserver'))
                } elseif ($inHubSec -and $tln -match '^(?i)ClientToken\s*=\s*([^#;\r\n]+)') {
                    $foundTok = $matches[1].Trim().Trim('"').Trim("'")
                    if (-not [string]::IsNullOrWhiteSpace($foundTok)) {
                        return $foundTok
                    }
                }
            }
        }
    }
    return $null
}

function Invoke-ServisHubBinaryUpload {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$UploadUrl,

        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [Parameter(Mandatory = $false)]
        [hashtable]$Headers = @{},

        [Parameter(Mandatory = $false)]
        [int]$TimeoutMs = 300000,

        [Parameter(Mandatory = $false)]
        [string]$LogLabel = ""
    )

    if (-not (Test-Path $FilePath -ErrorAction SilentlyContinue)) { return $false }
    $fi = Get-Item -Path $FilePath -ErrorAction SilentlyContinue
    if (-not $fi -or $fi.Length -le 0) { return $false }

    $inStream = $null
    $reqStream = $null
    $resp = $null
    try {
        $req = [System.Net.HttpWebRequest]::Create($UploadUrl)
        $req.Method = "POST"
        $req.ContentType = "application/octet-stream"
        $req.ContentLength = $fi.Length
        $req.AllowWriteStreamBuffering = $false
        $req.KeepAlive = $false
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        try { $req.ServicePoint.Expect100Continue = $false } catch {}
        $hasClientTokenHeader = $false
        if ($Headers) {
            foreach ($hk in $Headers.Keys) {
                if (-not [string]::IsNullOrWhiteSpace([string]$Headers[$hk])) {
                    $req.Headers.Add([string]$hk, [string]$Headers[$hk])
                    if ($hk -eq "X-ServisHub-Client-Token") { $hasClientTokenHeader = $true }
                }
            }
        }
        if (-not $hasClientTokenHeader) {
            $clientTok = Get-ServisHubClientToken -ReferenceFilePath $FilePath
            if ([string]::IsNullOrWhiteSpace($clientTok) -and -not [string]::IsNullOrWhiteSpace($env:SERVIS_HUB_CLIENT_TOKEN)) {
                $clientTok = $env:SERVIS_HUB_CLIENT_TOKEN.Trim()
            }
            if ([string]::IsNullOrWhiteSpace($clientTok)) {
                foreach ($iniCand in @("C:\setup\Wifi-Servis.ini", "C:\setup\Skripte\Wifi-Servis.ini", "C:\setup\Skripte\WIS.UI\Wifi-Servis.ini", "C:\Windows\Setup\Scripts\Wifi-Servis.ini")) {
                    if ($iniCand -and (Test-Path -LiteralPath $iniCand -ErrorAction SilentlyContinue)) {
                        $inHubSec = $false
                        foreach ($ln in (Get-Content -LiteralPath $iniCand -ErrorAction SilentlyContinue)) {
                            $tln = ([string]$ln).Trim()
                            if ($tln -match '^\[(.+)\]$') {
                                $inHubSec = ($matches[1].Trim().ToLowerInvariant() -in @('servishub', 'gdsserver'))
                            } elseif ($inHubSec -and $tln -match '^(?i)ClientToken\s*=\s*([^#;\r\n]+)') {
                                $foundTok = $matches[1].Trim().Trim('"').Trim("'")
                                if (-not [string]::IsNullOrWhiteSpace($foundTok)) {
                                    $clientTok = $foundTok
                                    break
                                }
                            }
                        }
                    }
                    if (-not [string]::IsNullOrWhiteSpace($clientTok)) { break }
                }
            }
            if (-not [string]::IsNullOrWhiteSpace($clientTok)) {
                $req.Headers.Add("X-ServisHub-Client-Token", $clientTok)
            }
        }

        $inStream = [System.IO.File]::OpenRead($FilePath)
        $reqStream = $req.GetRequestStream()
        $buffer = New-Object byte[] 262144
        while (($read = $inStream.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $reqStream.Write($buffer, 0, $read)
        }
        $reqStream.Close()
        $reqStream = $null
        $inStream.Close()
        $inStream = $null

        $resp = $req.GetResponse()
        $statusCode = [int]$resp.StatusCode
        $resp.Close()
        $resp = $null
        return ($statusCode -ge 200 -and $statusCode -lt 300)
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            $lbl = if ([string]::IsNullOrWhiteSpace($LogLabel)) { $fi.Name } else { $LogLabel }
            Write-ServisLog "Invoke-ServisHubBinaryUpload: Greska pri slanju $lbl na ServisHub ($($_.Exception.Message))." -Level "WARN" -Component "UpdateCache"
        }
        return $false
    } finally {
        if ($reqStream) { try { $reqStream.Dispose() } catch {} }
        if ($inStream) { try { $inStream.Dispose() } catch {} }
        if ($resp) { try { $resp.Close() } catch {} }
    }
}

function Send-UpdatePackageToServisHub {
    <#
    .SYNOPSIS
        Salje lokalni .msu ili .cab paket zakrpe na ServisHub HTTP API (/api/updates/upload).
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$HubUrl,

        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [Parameter(Mandatory = $false)]
        [string]$Filename = "",

        [Parameter(Mandatory = $false)]
        [string]$KbId = "",

        [Parameter(Mandatory = $false)]
        [string]$OsBuild = ""
    )

    if (-not (Test-Path $FilePath -ErrorAction SilentlyContinue)) { return $false }
    $fi = Get-Item -Path $FilePath -ErrorAction SilentlyContinue
    if (-not $fi -or $fi.Length -le 0) { return $false }

    $targetName = if ([string]::IsNullOrWhiteSpace($Filename)) { $fi.Name } else { $Filename }
    $effectiveBuild = if ([string]::IsNullOrWhiteSpace($OsBuild)) { Get-CurrentWindowsBuildNumber } else { $OsBuild.Trim() }

    $uploadUrl = "$($HubUrl.TrimEnd('/'))/api/updates/upload?filename=$([System.Uri]::EscapeDataString($targetName))"
    if (-not [string]::IsNullOrWhiteSpace($KbId)) {
        $uploadUrl = "${uploadUrl}&kb=$([System.Uri]::EscapeDataString($KbId))"
    }
    if (-not [string]::IsNullOrWhiteSpace($effectiveBuild)) {
        $uploadUrl = "${uploadUrl}&os_build=$([System.Uri]::EscapeDataString($effectiveBuild))"
    }

    $hdrs = @{ "X-Update-Filename" = $targetName }
    if (-not [string]::IsNullOrWhiteSpace($KbId)) { $hdrs["X-Update-KB"] = $KbId }
    if (-not [string]::IsNullOrWhiteSpace($effectiveBuild)) { $hdrs["X-OS-Build"] = $effectiveBuild }

    return (Invoke-ServisHubBinaryUpload -UploadUrl $uploadUrl -FilePath $FilePath -Headers $hdrs -TimeoutMs 300000 -LogLabel $targetName)
}

function Send-ModelDriverPackToServisHub {
    <#
    .SYNOPSIS
        Salje model-specificni <Model>.tar paket drajvera na ServisHub HTTP API (/api/drivers/model-pack/upload).
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$HubUrl,

        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [Parameter(Mandatory = $true)]
        [string]$CleanModel,

        [string]$OsBuild = ""
    )

    if (-not (Test-Path -LiteralPath $FilePath -ErrorAction SilentlyContinue)) { return $false }
    $fi = Get-Item -LiteralPath $FilePath -ErrorAction SilentlyContinue
    if (-not $fi -or $fi.Length -lt 512) { return $false }

    $effectiveBuild = if (-not [string]::IsNullOrWhiteSpace($OsBuild)) { $OsBuild.Trim() } else { Get-CurrentWindowsBuildNumber }
    $targetName = if ($FilePath -match '(?i)\.delta\.tar\.gz$') { "$CleanModel.delta.tar.gz" } else { "$CleanModel.tar" }
    $uploadUrl = "$($HubUrl.TrimEnd('/'))/api/drivers/model-pack/upload?model=$([System.Uri]::EscapeDataString($CleanModel))&filename=$([System.Uri]::EscapeDataString($targetName))&os_build=$([System.Uri]::EscapeDataString($effectiveBuild))"
    $hdrs = @{
        "X-Model-Name"     = $CleanModel
        "X-Model-Filename" = $targetName
        "X-OS-Build"       = $effectiveBuild
    }

    $ok = Invoke-ServisHubBinaryUpload -UploadUrl $uploadUrl -FilePath $FilePath -Headers $hdrs -TimeoutMs 1200000 -LogLabel $targetName
    if (-not $ok) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Send-ModelDriverPackToServisHub: Prvi pokusaj uploada $targetName nije uspeo. Pokrecem retry..." -Level "WARN" -Component "UpdateCache"
        }
        Start-Sleep -Seconds 2
        $ok = Invoke-ServisHubBinaryUpload -UploadUrl $uploadUrl -FilePath $FilePath -Headers $hdrs -TimeoutMs 1200000 -LogLabel "$targetName (retry)"
    }
    return $ok
}

function Send-ServisHubHarvestNotify {
    <#
    .SYNOPSIS
        Obavestava ServiceHub API (/api/drivers/pool/notify-harvest) da skenira i ingestuje
        novu Harvest tar arhivu odmah po zavrsetku SMB prenosa.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$HubUrl,

        [Parameter(Mandatory = $true)]
        [string]$CleanModel,

        [string]$ArchiveFileName = "",

        [string]$OsBuild = ""
    )

    if ([string]::IsNullOrWhiteSpace($HubUrl)) { return $false }
    $notifyUrl = "$($HubUrl.TrimEnd('/'))/api/drivers/pool/notify-harvest"
    $effectiveBuild = if (-not [string]::IsNullOrWhiteSpace($OsBuild)) { $OsBuild.Trim() } else { Get-CurrentWindowsBuildNumber }
    $payloadObj = [ordered]@{
        model    = $CleanModel
        archive  = if ([string]::IsNullOrWhiteSpace($ArchiveFileName)) { "$CleanModel.tar" } else { $ArchiveFileName }
        os_build = $effectiveBuild
    }
    $bodyJson = ($payloadObj | ConvertTo-Json -Compress)

    $reqHeaders = @{}
    $clientTok = Get-ServisHubClientToken
    if ([string]::IsNullOrWhiteSpace($clientTok) -and -not [string]::IsNullOrWhiteSpace($env:SERVIS_HUB_CLIENT_TOKEN)) {
        $clientTok = $env:SERVIS_HUB_CLIENT_TOKEN.Trim()
    }
    if ([string]::IsNullOrWhiteSpace($clientTok)) {
        foreach ($iniCand in @("C:\setup\Wifi-Servis.ini", "C:\setup\Skripte\Wifi-Servis.ini", "C:\setup\Skripte\WIS.UI\Wifi-Servis.ini", "C:\Windows\Setup\Scripts\Wifi-Servis.ini")) {
            if ($iniCand -and (Test-Path -LiteralPath $iniCand -ErrorAction SilentlyContinue)) {
                $inHubSec = $false
                foreach ($ln in (Get-Content -LiteralPath $iniCand -ErrorAction SilentlyContinue)) {
                    $tln = ([string]$ln).Trim()
                    if ($tln -match '^\[(.+)\]$') {
                        $inHubSec = ($matches[1].Trim().ToLowerInvariant() -in @('servishub', 'gdsserver'))
                    } elseif ($inHubSec -and $tln -match '^(?i)ClientToken\s*=\s*([^#;\r\n]+)') {
                        $foundTok = $matches[1].Trim().Trim('"').Trim("'")
                        if (-not [string]::IsNullOrWhiteSpace($foundTok)) {
                            $clientTok = $foundTok
                            break
                        }
                    }
                }
            }
            if (-not [string]::IsNullOrWhiteSpace($clientTok)) { break }
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($clientTok)) {
        $reqHeaders["X-ServisHub-Client-Token"] = $clientTok
    }

    try {
        $irmParams = @{
            Uri         = $notifyUrl
            Method      = "Post"
            ContentType = "application/json; charset=utf-8"
            Body        = $bodyJson
            TimeoutSec  = 15
            ErrorAction = "Stop"
        }
        if ($reqHeaders.Count -gt 0) {
            $irmParams["Headers"] = $reqHeaders
        }
        $resp = Invoke-RestMethod @irmParams
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "ServiceHub obavesten o novoj Harvest arhivi ($CleanModel): status=$($resp.status)" -Level "INFO" -Component "DriverHarvest"
        }
        return $true
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Send-ServisHubHarvestNotify upozorenje ($CleanModel): $($_.Exception.Message)" -Level "WARN" -Component "DriverHarvest"
        }
        return $false
    }
}

function Copy-FileWithHeartbeat {
    <#
    .SYNOPSIS
        Kopira veliki fajl u 4 MB blokovima sa periodicnim IPC/log heartbeat-om i
        osvezavanjem SMB harvest lock-a da dugi prenosi ne bi delovali zamrznuto.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$SourcePath,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath,

        [string]$Label = "",

        [string]$HarvestLockPath = ""
    )

    if (-not (Test-Path -LiteralPath $SourcePath -ErrorAction SilentlyContinue)) {
        throw "Izvorni fajl ne postoji: $SourcePath"
    }
    $srcInfo = Get-Item -LiteralPath $SourcePath -ErrorAction Stop
    $totalBytes = [long]$srcInfo.Length
    $dispLabel = if ([string]::IsNullOrWhiteSpace($Label)) { $srcInfo.Name } else { $Label }

    $bufSize = 4194304  # 4 MB
    $buffer = New-Object byte[] $bufSize
    $inFs = $null
    $outFs = $null
    $swCopy = [System.Diagnostics.Stopwatch]::StartNew()
    $copiedBytes = [long]0
    $lastIpcSec = -15
    $lastLogSec = 0
    $lastLockSec = 0

    try {
        $inFs = [System.IO.File]::OpenRead($SourcePath)
        $outFs = [System.IO.File]::Create($DestinationPath)
        while (($bytesRead = $inFs.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $outFs.Write($buffer, 0, $bytesRead)
            $copiedBytes += [long]$bytesRead

            $elapsedSec = [int]$swCopy.Elapsed.TotalSeconds
            $pct = if ($totalBytes -gt 0) { [int][Math]::Min(100, [Math]::Round(([double]$copiedBytes / [double]$totalBytes) * 100.0)) } else { 100 }
            $copiedMb = [Math]::Round($copiedBytes / 1MB, 1)
            $totalMb = [Math]::Round($totalBytes / 1MB, 1)
            $mbps = if ($swCopy.Elapsed.TotalSeconds -gt 0.2) { [Math]::Round(($copiedBytes / 1MB) / $swCopy.Elapsed.TotalSeconds, 1) } else { 0.0 }

            if (($elapsedSec - $lastIpcSec) -ge 15) {
                $lastIpcSec = $elapsedSec
                if (Get-Command Send-IpcStatus -ErrorAction SilentlyContinue) {
                    Send-IpcStatus -SubPhase "Prenos na NAS ($pct%)" -StatusMessage "Prebacujem $dispLabel na NAS ($pct%, $copiedMb / $totalMb MB, ${mbps} MB/s)..."
                }
            }
            if (($elapsedSec - $lastLogSec) -ge 60) {
                $lastLogSec = $elapsedSec
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Copy-FileWithHeartbeat: $dispLabel -> $pct% ($copiedMb / $totalMb MB, ${mbps} MB/s, ${elapsedSec}s)." -Level "INFO" -Component "DriverHarvest"
                }
            }
            if ($HarvestLockPath -and ($elapsedSec - $lastLockSec) -ge 120) {
                $lastLockSec = $elapsedSec
                try {
                    if (Test-Path -LiteralPath $HarvestLockPath -ErrorAction SilentlyContinue) {
                        (Get-Item -LiteralPath $HarvestLockPath -ErrorAction SilentlyContinue).LastWriteTime = [datetime]::Now
                    }
                } catch {}
            }
        }
        $outFs.Flush()
    } finally {
        if ($outFs) { try { $outFs.Dispose() } catch {} }
        if ($inFs) { try { $inFs.Dispose() } catch {} }
    }
}

function Connect-ServisNasUpdatesShare {
    <#
    .SYNOPSIS
        Povezuje se na SMB NAS deljenje pokusavajuci redom ShareName, WIS i Servis.
    #>
    [CmdletBinding()]
    param(
        [switch]$CreateUpdatesDir,
        [string]$Subfolder = ""
    )

    $result = @{
        Connected  = $false
        UncShare   = $null
        UpdatesDir = $null
        NasHost    = $null
        Username   = "admin"
        Password   = ""
    }

    try {
        $nas = Get-ServisNasSettings
        if (-not $nas -or $nas.Enabled -ne "1" -or [string]::IsNullOrWhiteSpace($nas.NasHost)) {
            return $result
        }

        if (-not (Test-NasHostOnline -NasHost $nas.NasHost)) {
            return $result
        }

        # Osiguraj SMB Guest pristup i potpisivanje u registru (Windows 11 hardening bypass)
        try {
            $lanmanPath = "HKLM:\SYSTEM\CurrentControlSet\Services\LanmanWorkstation\Parameters"
            if (-not (Test-Path $lanmanPath)) {
                New-Item -Path $lanmanPath -Force -ErrorAction SilentlyContinue | Out-Null
            }
            Set-ItemProperty -Path $lanmanPath -Name "AllowInsecureGuestAuth" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
            Set-ItemProperty -Path $lanmanPath -Name "RequireSecuritySignature" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
        } catch {}

        $uName = if ($nas.Username) { $nas.Username } else { "admin" }
        $uPass = if ($nas.Password -and $nas.Password -ne "promeni_lozinku" -and $nas.Password -ne "CHANGE_ME") { $nas.Password } else { "" }
        $userArg = if ($uName -match "\\") { $uName } else { "$($nas.NasHost)\$uName" }

        $result.NasHost = $nas.NasHost
        $result.Username = $uName
        $result.Password = $uPass

        $shareCandidates = @($nas.ShareName, "Servis", "WIS") | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique
        $subFolder = if (-not [string]::IsNullOrWhiteSpace($Subfolder)) {
            $Subfolder.Trim()
        } elseif ($nas.UpdatesSubfolder) {
            $nas.UpdatesSubfolder
        } else {
            "Updates\Win11"
        }

        $fallbackShare = $null
        $fallbackUpdatesDir = $null

        foreach ($shareName in $shareCandidates) {
            $candUnc = "\\$($nas.NasHost)\$shareName"
            $authOk = $false
            if (-not [string]::IsNullOrWhiteSpace($uPass)) {
                & net.exe use $candUnc $uPass "/user:$userArg" /persistent:no >$null 2>&1
                if ($LASTEXITCODE -eq 0) {
                    $authOk = $true
                } else {
                    & net.exe use $candUnc $uPass "/user:$uName" /persistent:no >$null 2>&1
                    if ($LASTEXITCODE -eq 0) { $authOk = $true }
                }
            }
            if (-not $authOk) {
                & net.exe use $candUnc '""' /user:guest /persistent:no >$null 2>&1
            }

            if (Test-Path $candUnc -ErrorAction SilentlyContinue) {
                $candUpdatesDir = Join-Path $candUnc $subFolder
                if (Test-Path $candUpdatesDir -ErrorAction SilentlyContinue) {
                    if ($fallbackShare -and $fallbackShare -ne $candUnc) {
                        $null = & cmd.exe /c "net.exe use `"$fallbackShare`" /delete /y >nul 2>&1"
                    }
                    $result.Connected = $true
                    $result.UncShare = $candUnc
                    $result.UpdatesDir = $candUpdatesDir
                    return $result
                }

                if (-not $fallbackShare) {
                    $fallbackShare = $candUnc
                    $fallbackUpdatesDir = $candUpdatesDir
                } else {
                    $null = & cmd.exe /c "net.exe use `"$candUnc`" /delete /y >nul 2>&1"
                }
            }
        }

        if ($fallbackShare) {
            if ($CreateUpdatesDir -and $fallbackUpdatesDir) {
                try {
                    New-Item -Path $fallbackUpdatesDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                } catch {}
            }
            $result.Connected = $true
            $result.UncShare = $fallbackShare
            $result.UpdatesDir = $fallbackUpdatesDir
        }
    } catch {}

    return $result
}

function Disconnect-ServisNasUpdatesShare {
    <#
    .SYNOPSIS
        Bezbedno zatvara otvorenu SMB sesiju prema NAS serveru.
    #>
    [CmdletBinding()]
    param(
        [string]$UncShare = ""
    )

    try {
        if (-not [string]::IsNullOrWhiteSpace($UncShare)) {
            $null = & cmd.exe /c "net.exe use `"$UncShare`" /delete /y >nul 2>&1"
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Mrezna SMB sesija sa NAS serverom ($UncShare) je bezbedno zatvorena." -Level "DEBUG" -Component "NAS"
            }
        } else {
            $null = & cmd.exe /c "net.exe use * /delete /y >nul 2>&1"
        }
    } catch {}
}

function Invoke-NasUpdatePrePatch {
    <#
    .SYNOPSIS
        Pre-patch faza kumulativnih zakrpi i lokalnih drajvera sa lokalnog servisnog NAS servera.
    .DESCRIPTION
        Ukoliko je u Wifi-Servis.ini pod [ServisNas] omogucen NAS kes, povezuje se
        na SMB share (kandidati ShareName, WIS, Servis), skenira .msu i .cab pakete
        i tiho ih instalira pre COM API pretrage. Kada SMB nije dostupan ili nema
        paketa, koristi ServiceHub HTTP API fallback (/api/updates/status i /download).
        Takodje poziva pre-instalaciju drajvera modela i proveru mreznih drajvera sa NAS-a.
    #>
    [CmdletBinding()]
    param(
        [switch]$SkipDriverPreInstall
    )
    try {
        $nas = Get-ServisNasSettings
        $wuMode = Get-WUConfigMode
        $currBuild = Get-CurrentWindowsBuildNumber
        $handledKbs = @{}
        $smbPackagesFound = 0

        if ($nas -and $nas.Enabled -eq "1" -and -not [string]::IsNullOrWhiteSpace($nas.NasHost) -and (Test-NasHostOnline -NasHost $nas.NasHost)) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Proveravam dostupnost servisnog NAS servera na $($nas.NasHost)..." -Level "INFO" -Component "NAS"
            }

            $smbCtx = Connect-ServisNasUpdatesShare
            if ($smbCtx.Connected) {
                $uncShare = $smbCtx.UncShare
                $targetUpdatesDir = $smbCtx.UpdatesDir
                $uName = $smbCtx.Username
                $uPass = $smbCtx.Password

                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "NAS host $($nas.NasHost) je dostupan. Povezujem se na mrezni resurs $uncShare (Korisnik: $uName)..." -Level "INFO" -Component "NAS"
                }

                # V350-05 / IMP-60: NAS Wifi-Servis.ini ima prioritet nad lokalnim ISO INI fajlom
                $wuMode = Get-WUConfigMode -NasShareRoot $uncShare
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Rezim Windows Update-a (NAS prioritet): $wuMode" -Level "INFO" -Component "NAS"
                }

                try {
                    # 1. Lokalni .msu i .cab paketi preko SMB-a
                    if ($wuMode -eq "DriversOnly") {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Rezim rada je DriversOnly. Preskacem instalaciju kumulativnih .msu/.cab zakrpi sa NAS servera jer su vec integrisane u sistem." -Level "INFO" -Component "NAS"
                        }
                    } else {
                        if ($targetUpdatesDir -and (Test-Path $targetUpdatesDir -ErrorAction SilentlyContinue)) {
                            $pkgList = @(Get-ChildItem -Path $targetUpdatesDir -File -ErrorAction SilentlyContinue | Where-Object {
                                ($_.Extension -eq ".msu" -or $_.Extension -eq ".cab") -and ($_.Name -notmatch '(?i)^(wsusscan\.cab|.*aggregatedmetadata.*\.cab)$')
                            } | Sort-Object Name)

                            if ($pkgList.Count -gt 0) {
                                $smbPackagesFound = $pkgList.Count
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Pronadjeno $($pkgList.Count) .msu/.cab paketa na NAS serveru ($targetUpdatesDir). Pokrecem brzi pre-patch..." -Level "INFO" -Component "NAS"
                                }
                                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                                    Show-ServisDashboard -LiveStatus "Instaliram lokalne zakrpe sa NAS servera ($($pkgList.Count) paketa)..."
                                }

                                $idx = 0
                                foreach ($pkg in $pkgList) {
                                    $idx++
                                    if (-not (Test-UpdatePackageBuildCompatible -CurrentBuild $currBuild -PackageName $pkg.Name)) {
                                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                            Write-ServisLog "[$idx/$($pkgList.Count)] Paket $($pkg.Name) pripada drugom Windows OSBuild-u (sistem: $currBuild). Preskacem." -Level "INFO" -Component "NAS"
                                        }
                                        continue
                                    }
                                    $kbCheck = $null
                                    if ($pkg.Name -match '(?i)(KB\d{5,8})') {
                                        $kbCheck = $matches[1].ToUpper()
                                        $alreadyInstalled = Get-HotFix -Id $kbCheck -ErrorAction SilentlyContinue
                                        if ($alreadyInstalled) {
                                            $handledKbs[$kbCheck] = $true
                                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                                Write-ServisLog "[$idx/$($pkgList.Count)] Zakrpa $kbCheck ($($pkg.Name)) je vec instalirana na sistemu. Preskacem." -Level "INFO" -Component "NAS"
                                            }
                                            continue
                                        }
                                    }

                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "[$idx/$($pkgList.Count)] Preuzimam i instaliram lokalni NAS pre-patch: $($pkg.Name)..." -Level "STEP" -Component "NAS"
                                    }
                                    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                                        Show-ServisDashboard -LiveStatus "[$idx/$($pkgList.Count)] NAS pre-patch: $($pkg.Name)..."
                                    }

                                    # Sekvencijalno kopiranje na lokalni NVMe SSD pre poziva wusa.exe/dism.exe
                                    $localPkgPath = Join-Path $env:TEMP $pkg.Name
                                    $targetExecPkg = $pkg.FullName
                                    $swCopy = [System.Diagnostics.Stopwatch]::StartNew()
                                    try {
                                        Copy-Item -Path $pkg.FullName -Destination $localPkgPath -Force -ErrorAction Stop
                                        $swCopy.Stop()
                                        if (Test-Path $localPkgPath) {
                                            $targetExecPkg = $localPkgPath
                                            if (Get-Command Add-WisBenchmarkTransfer -ErrorAction SilentlyContinue) {
                                                Add-WisBenchmarkTransfer -Source "lan_hit" -Category "update" -Bytes ([long]$pkg.Length) -DurationMs $swCopy.Elapsed.TotalMilliseconds -ItemName $pkg.Name | Out-Null
                                            }
                                        }
                                    } catch {}

                                    try {
                                        $instRes = Install-LocalUpdatePackageFile -PackagePath $targetExecPkg -DisplayName $pkg.Name
                                        if ($instRes.Success -and $kbCheck) {
                                            $handledKbs[$kbCheck] = $true
                                        }
                                    } finally {
                                        if ($localPkgPath -and (Test-Path $localPkgPath)) {
                                            Remove-Item -Path $localPkgPath -Force -ErrorAction SilentlyContinue
                                        }
                                    }
                                }
                            } else {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Nisu pronadjeni .msu/.cab paketi u $targetUpdatesDir na NAS serveru." -Level "INFO" -Component "NAS"
                                }
                            }
                        } else {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "Direktorijum sa azuriranjima $targetUpdatesDir nije dostupan na NAS deljenju." -Level "WARN" -Component "NAS"
                            }
                        }
                    }

                    # 2. Pre-instalacija kompletnih drajvera za model racunara sa NAS-a (uz deljenje SMB sesije)
                    if (-not $SkipDriverPreInstall) {
                        Invoke-ModelDriversPreInstall -ExistingUncShare $uncShare
                    } elseif (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "Preskacem pre-instalaciju <Model>.tar drajvera u Invoke-NasUpdatePrePatch (SkipDriverPreInstall=True)." -Level "INFO" -Component "NAS"
                    }

                    # 3. Provera i instalacija mreznih drajvera sa NAS skladista ako racunaru nedostaju mrezni adapteri
                    try {
                        $netAdapters = Get-NetAdapter -ErrorAction SilentlyContinue
                        if (-not $netAdapters -or $netAdapters.Count -eq 0) {
                            # Osiguraj SMB sesiju ako je u medjuvremenu zatvorena
                            if (-not (Test-Path $uncShare)) {
                                $userArg = if ($uName -match "\\") { $uName } else { "$($nas.NasHost)\$uName" }
                                & net.exe use $uncShare $uPass "/user:$userArg" /persistent:no >$null 2>&1
                                if ($LASTEXITCODE -ne 0) {
                                    & net.exe use $uncShare $uPass "/user:$uName" /persistent:no >$null 2>&1
                                }
                            }

                            $harvestedNetDir = Join-Path $uncShare "Drivers\Harvested\Net"
                            if (Test-Path $harvestedNetDir) {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Detektovan nedostatak mreznih adaptera. Skeniram bazu drajvera na NAS-u ($harvestedNetDir)..." -Level "STEP" -Component "NAS"
                                }
                                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                                    Show-ServisDashboard -LiveStatus "Instaliram mrezne drajvere sa NAS harvested baze..."
                                }

                                $cleanModel = Get-CleanComputerModel
                                $installedHarvested = $false

                                if ($cleanModel -and $cleanModel -ne "Unknown_Model") {
                                    $modelHarvestDir = Join-Path $harvestedNetDir $cleanModel
                                    if (Test-Path $modelHarvestDir) {
                                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                            Write-ServisLog "Pronadjen namenski paket mreznih drajvera za model $cleanModel na NAS-u. Pokrecem pnputil..." -Level "INFO" -Component "NAS"
                                        }
                                        $null = Invoke-SafePnpUtilAddDriver -Path $modelHarvestDir -ModelName $cleanModel
                                        $installedHarvested = $true
                                    }
                                }

                                if (-not $installedHarvested) {
                                    $infFiles = Get-ChildItem -Path $harvestedNetDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue
                                    if ($infFiles -and $infFiles.Count -gt 0) {
                                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                            Write-ServisLog "Skeniram i instaliram sve dostupne mrezne drajvere sa NAS-a ($($infFiles.Count) .inf fajlova)..." -Level "INFO" -Component "NAS"
                                        }
                                        $null = Invoke-SafePnpUtilAddDriver -Path $harvestedNetDir -ModelName $cleanModel
                                        $installedHarvested = $true
                                    }
                                }

                                if ($installedHarvested) {
                                    Start-Sleep -Seconds 4
                                    $postNet = Get-NetAdapter -ErrorAction SilentlyContinue
                                    if ($postNet -and $postNet.Count -gt 0) {
                                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                            Write-ServisLog "Mrezni drajveri uspesno instalirani sa NAS-a. Prepoznato $($postNet.Count) mrezna adaptera." -Level "SUCCESS" -Component "NAS"
                                        }
                                    }
                                }
                            }
                        }
                    } catch {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Upozorenje pri proveri harvested mreznih drajvera sa NAS-a: $($_.Exception.Message)" -Level "WARN" -Component "NAS"
                        }
                    }
                } finally {
                    Disconnect-ServisNasUpdatesShare -UncShare $uncShare
                }
            }
        } else {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "NAS SMB pre-patch je preskocen (iskljucen ili host nije dostupan preko SMB). Proveravam ServiceHub HTTP kes..." -Level "INFO" -Component "NAS"
            }
        }

        # 4. ServiceHub HTTP fallback kada SMB nije uspeo ili kada zelimo dopunu sa Hub-a
        if ($wuMode -ne "DriversOnly" -and $smbPackagesFound -eq 0) {
            $hubUrl = Get-WisUpdateHubEndpoint
            if ($hubUrl) {
                try {
                    $statusUri = if (-not [string]::IsNullOrWhiteSpace($currBuild)) {
                        "$hubUrl/api/updates/status?os_build=$([System.Uri]::EscapeDataString($currBuild))"
                    } else {
                        "$hubUrl/api/updates/status"
                    }
                    $statusResp = Invoke-RestMethod -Uri $statusUri -Method Get -TimeoutSec 10 -ErrorAction Stop
                    $hubPackages = if ($statusResp -and $statusResp.packages) { @($statusResp.packages) } else { @() }
                    $hubPackages = @($hubPackages | Where-Object {
                        $_.filename -and $_.filename -notmatch '(?i)^(wsusscan\.cab|.*aggregatedmetadata.*\.cab)$' -and $_.filename -match '(?i)\.(msu|cab)$'
                    } | Sort-Object filename)

                    if ($hubPackages.Count -gt 0) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "ServiceHub ($hubUrl) prijavio $($hubPackages.Count) kesiranih paketa zakrpi. Pokrecem HTTP pre-patch fallback..." -Level "INFO" -Component "NAS"
                        }
                        if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                            Show-ServisDashboard -LiveStatus "Instaliram zakrpe sa ServiceHub HTTP kesa ($($hubPackages.Count) paketa)..."
                        }

                        $hubIdx = 0
                        foreach ($hp in $hubPackages) {
                            $hubIdx++
                            $fname = [string]$hp.filename
                            $hpBuild = if ($hp.os_build) { [string]$hp.os_build } else { "" }
                            if (-not (Test-UpdatePackageBuildCompatible -CurrentBuild $currBuild -PackageName $fname -PackageOsBuild $hpBuild)) {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "[$hubIdx/$($hubPackages.Count)] ServiceHub zakrpa $fname ($hpBuild) nije za OSBuild $currBuild. Preskacem." -Level "INFO" -Component "NAS"
                                }
                                continue
                            }
                            $kbHub = if ($hp.kb) { ([string]$hp.kb).ToUpper() } elseif ($fname -match '(?i)(KB\d{5,8})') { $matches[1].ToUpper() } else { $null }

                            if ($kbHub -and $handledKbs.ContainsKey($kbHub)) { continue }
                            if ($kbHub) {
                                $hotfixCheck = Get-HotFix -Id $kbHub -ErrorAction SilentlyContinue
                                if ($hotfixCheck) {
                                    $handledKbs[$kbHub] = $true
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "[$hubIdx/$($hubPackages.Count)] ServiceHub zakrpa $kbHub ($fname) je vec instalirana. Preskacem." -Level "INFO" -Component "NAS"
                                    }
                                    continue
                                }
                            }

                            $dlUrl = "$hubUrl/api/updates/download?filename=$([System.Uri]::EscapeDataString($fname))"
                            $localHubPkg = Join-Path $env:TEMP $fname
                            try {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "[$hubIdx/$($hubPackages.Count)] Preuzimam zakrpu $fname sa ServiceHub-a..." -Level "STEP" -Component "NAS"
                                }
                                if (Receive-UpdateFileFromUrl -Url $dlUrl -DestinationPath $localHubPkg -TimeoutMs 300000) {
                                    $instRes = Install-LocalUpdatePackageFile -PackagePath $localHubPkg -DisplayName $fname
                                    if ($instRes.Success -and $kbHub) {
                                        $handledKbs[$kbHub] = $true
                                    }
                                } else {
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "[$hubIdx/$($hubPackages.Count)] Neuspelo preuzimanje paketa $fname sa ServiceHub-a." -Level "WARN" -Component "NAS"
                                    }
                                }
                            } finally {
                                if (Test-Path $localHubPkg) {
                                    Remove-Item -Path $localHubPkg -Force -ErrorAction SilentlyContinue
                                }
                            }
                        }
                    }
                } catch {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "ServiceHub HTTP kes zakrpi nije dostupan ($($_.Exception.Message)). Nastavljam sa standardnim Windows Update-om." -Level "INFO" -Component "NAS"
                    }
                }
            }
        }

        try {
            if (-not (Test-Path "C:\setup" -ErrorAction SilentlyContinue)) {
                New-Item -Path "C:\setup" -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
            }
            Set-Content -Path "C:\setup\nas-prepatch-done.flag" -Value (Get-Date).ToString("o") -Encoding UTF8 -Force -ErrorAction SilentlyContinue
        } catch {}
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Greska tokom NAS pre-patch ciklusa: $($_.Exception.Message)" -Level "WARN" -Component "NAS"
        }
    }
}

function Save-UpdatePackageFromMsCatalog {
    <#
    .SYNOPSIS
        Preuzima samostalni Windows 11/10 x64 .msu/.cab paket zakrpe iz Microsoft Update Catalog-a po KB broju.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [string]$KbId,

        [Parameter(Mandatory = $true)]
        [string]$DestinationDir,

        [Parameter(Mandatory = $false)]
        [string]$PreferredTitle = ""
    )

    $normKb = $KbId.Trim().ToUpper()
    if ($normKb -notmatch '^KB\d{5,8}$') {
        if ($normKb -match '^\d{5,8}$') {
            $normKb = "KB$normKb"
        } else {
            return $null
        }
    }

    try {
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls12
    } catch {}

    $userAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    $searchUrl = "https://www.catalog.update.microsoft.com/Search.aspx?q=$([System.Uri]::EscapeDataString($normKb))"
    $searchHtml = ""
    try {
        $req = [System.Net.HttpWebRequest]::Create($searchUrl)
        $req.Method = "GET"
        $req.Timeout = 25000
        $req.UserAgent = $userAgent
        $resp = $req.GetResponse()
        $stream = $resp.GetResponseStream()
        $reader = New-Object System.IO.StreamReader($stream, [System.Text.Encoding]::UTF8)
        $searchHtml = $reader.ReadToEnd()
        $reader.Close()
        $stream.Close()
        $resp.Close()
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Save-UpdatePackageFromMsCatalog: Greska pretrage kataloga za ${normKb}: $($_.Exception.Message)" -Level "WARN" -Component "UpdateCache"
        }
        return $null
    }

    $regexOpts = [System.Text.RegularExpressions.RegexOptions]::Singleline -bor [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
    $rowMatches = [regex]::Matches($searchHtml, '<tr\s+id="([a-f0-9\-]+)_R\d+"[^>]*>(.*?)</tr>', $regexOpts)
    if ($rowMatches.Count -eq 0) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Save-UpdatePackageFromMsCatalog: Nema rezultata u Microsoft Katalogu za $normKb." -Level "INFO" -Component "UpdateCache"
        }
        return $null
    }

    $preferredRelease = ""
    if ($PreferredTitle -match '(?i)\b(2[1-9]H[12])\b') {
        $preferredRelease = $matches[1].ToLower()
    }

    $candidates = New-Object System.Collections.Generic.List[PSCustomObject]
    foreach ($m in $rowMatches) {
        $guid = $m.Groups[1].Value
        $rowHtml = $m.Groups[2].Value
        $tdMatches = [regex]::Matches($rowHtml, '<td[^>]*>(.*?)</td>', $regexOpts)
        if ($tdMatches.Count -lt 5) { continue }

        $rawTitle = $tdMatches[1].Groups[1].Value
        $cleanTitle = ([regex]::Replace($rawTitle, '<[^>]+>', ' ')).Trim()
        $rawProducts = $tdMatches[2].Groups[1].Value
        $cleanProducts = ([regex]::Replace($rawProducts, '<[^>]+>', ' ')).Trim()
        $combText = ($cleanTitle + " " + $cleanProducts).ToLower()

        if ($combText -match '(arm64|\barm\b|itanium|ia64|\bx86\b|32-bit|32bit)') { continue }
        if ($combText -match 'windows server' -and $combText -notmatch 'windows 11' -and $combText -notmatch 'windows 10') { continue }

        $isWin11 = ($combText -match 'windows 11')
        $isWin10 = ($combText -match 'windows 10')
        if (-not $isWin11 -and -not $isWin10) { continue }

        $score = 0
        if ($isWin11) { $score += 100 }
        if ($combText -match '\bx64\b|x64-based') { $score += 20 }
        if ($preferredRelease -and $combText.Contains($preferredRelease)) { $score += 50 }

        $candidates.Add([PSCustomObject]@{
            UpdateId = $guid
            Title    = $cleanTitle
            Score    = $score
        })
    }

    if ($candidates.Count -eq 0) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Save-UpdatePackageFromMsCatalog: Nijedan kandidat za $normKb ne odgovara Windows 11/10 x64 platformi." -Level "INFO" -Component "UpdateCache"
        }
        return $null
    }

    $bestMatch = $candidates | Sort-Object -Property Score -Descending | Select-Object -First 1
    $updateId = $bestMatch.UpdateId

    $dialogUrl = "https://www.catalog.update.microsoft.com/DownloadDialog.aspx"
    $dialogHtml = ""
    try {
        $dlgReq = [System.Net.HttpWebRequest]::Create($dialogUrl)
        $dlgReq.Method = "POST"
        $dlgReq.ContentType = "application/x-www-form-urlencoded"
        $dlgReq.UserAgent = $userAgent
        $dlgReq.Timeout = 25000

        $payloadJson = '[{"size":0,"languages":"","uidInfo":"' + $updateId + '","updateID":"' + $updateId + '"}]'
        $postParam = "updateIDs=" + [System.Uri]::EscapeDataString($payloadJson)
        $byteData = [System.Text.Encoding]::UTF8.GetBytes($postParam)
        $dlgReq.ContentLength = $byteData.Length
        $reqStream = $dlgReq.GetRequestStream()
        $reqStream.Write($byteData, 0, $byteData.Length)
        $reqStream.Close()

        $dlgResp = $dlgReq.GetResponse()
        $dStream = $dlgResp.GetResponseStream()
        $dReader = New-Object System.IO.StreamReader($dStream, [System.Text.Encoding]::UTF8)
        $dialogHtml = $dReader.ReadToEnd()
        $dReader.Close()
        $dStream.Close()
        $dlgResp.Close()
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Save-UpdatePackageFromMsCatalog: Neuspeh dohvatanja download linka za ${normKb} ($($_.Exception.Message))." -Level "WARN" -Component "UpdateCache"
        }
        return $null
    }

    $allUrls = New-Object System.Collections.Generic.List[string]
    $urlMatches = [regex]::Matches($dialogHtml, 'downloadInformation\[\d+\]\.files\[\d+\]\.url\s*=\s*[''"]([^''"]+)[''"]')
    foreach ($um in $urlMatches) {
        $uStr = $um.Groups[1].Value.Trim()
        if ($uStr -match '(?i)^https?://.*\.(msu|cab)(\?|$)' -and -not $allUrls.Contains($uStr)) {
            $allUrls.Add($uStr)
        }
    }
    if ($allUrls.Count -eq 0) {
        $rawMatches = [regex]::Matches($dialogHtml, 'https?://[^\s''"<>]+\.(?:msu|cab)', [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
        foreach ($rm in $rawMatches) {
            $uStr = $rm.Groups[0].Value.Trim()
            if (-not $allUrls.Contains($uStr)) {
                $allUrls.Add($uStr)
            }
        }
    }

    if ($allUrls.Count -eq 0) {
        return $null
    }

    # Prioritet imaju .msu paketi (narocito oni sa KB brojem u URL-u), pa zatim .cab
    $kbLower = $normKb.ToLower()
    $orderedUrls = @($allUrls | Sort-Object -Property @(
        @{ Expression = { if ($_ -match '(?i)\.msu(\?|$)') { 0 } else { 1 } } },
        @{ Expression = { if ($_.ToLower().Contains($kbLower)) { 0 } else { 1 } } },
        @{ Expression = { if ($_.ToLower().Contains("x64")) { 0 } else { 1 } } }
    ))

    foreach ($dlUrl in $orderedUrls) {
        $ext = if ($dlUrl -match '(?i)\.cab(\?|$)') { ".cab" } else { ".msu" }
        $destFileName = "Windows11.0-$normKb-x64$ext"
        $tempDlPath = Join-Path $env:TEMP "$destFileName.tmp"
        $destFilePath = Join-Path $DestinationDir $destFileName

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Save-UpdatePackageFromMsCatalog: Preuzimam $normKb ($ext) za NAS kes..." -Level "INFO" -Component "UpdateCache"
        }

        if (Receive-UpdateFileFromUrl -Url $dlUrl -DestinationPath $tempDlPath -TimeoutMs 600000 -MinBytes 65536) {
            try {
                if (-not (Test-Path $DestinationDir -ErrorAction SilentlyContinue)) {
                    New-Item -Path $DestinationDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                }
                if (Test-Path $destFilePath) {
                    Remove-Item -Path $destFilePath -Force -ErrorAction SilentlyContinue
                }
                Copy-Item -Path $tempDlPath -Destination $destFilePath -Force -ErrorAction Stop
                if (Test-Path $destFilePath) {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "Save-UpdatePackageFromMsCatalog: Paket $destFileName uspesno sacuvan u $DestinationDir." -Level "SUCCESS" -Component "UpdateCache"
                    }
                    return $destFilePath
                }
            } catch {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Save-UpdatePackageFromMsCatalog: Greska pri cuvanju $destFileName ($($_.Exception.Message))." -Level "WARN" -Component "UpdateCache"
                }
            } finally {
                if (Test-Path $tempDlPath) {
                    Remove-Item -Path $tempDlPath -Force -ErrorAction SilentlyContinue
                }
            }
        }
    }

    return $null
}

function Export-ServisWindowsUpdates {
    <#
    .SYNOPSIS
        Dvosmerno arhivira preuzete/instalirane Windows Update zakrpe na NAS/ServiceHub kes.
    .DESCRIPTION
        Za ne-drajverske zakrpe (uz iskljucenje dnevnih Defender/MSRT paketa) proverava da li
        vec postoje na NAS skladistu (SMB ili ServiceHub HTTP). Nedostajuce KB pakete
        prvo bere iz lokalnog WUA kesa (C:\Windows\SoftwareDistribution\Download), zatim
        sa direktnih BundledUpdates DownloadUrl adresa, a za UUP kumulativne zakrpe bez
        standalone fajla koristi Microsoft Update Catalog (lokalno ili preko /api/updates/cache-kb).
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $false)]
        $Updates = @(),

        [switch]$Force
    )

    $flatUpdates = New-Object System.Collections.Generic.List[object]
    if ($Updates -is [System.Collections.IEnumerable] -and -not ($Updates -is [string])) {
        foreach ($entry in $Updates) {
            if ($null -eq $entry) { continue }
            $hasTitle = $false
            try { if ($entry.Title) { $hasTitle = $true } } catch {}
            if (-not $hasTitle -and ($entry -is [System.Collections.IEnumerable]) -and -not ($entry -is [string])) {
                foreach ($sub in $entry) {
                    if ($null -ne $sub) { $flatUpdates.Add($sub) }
                }
            } else {
                $flatUpdates.Add($entry)
            }
        }
    } elseif ($null -ne $Updates) {
        $flatUpdates.Add($Updates)
    }

    if ($flatUpdates.Count -eq 0) {
        return
    }

    $skipKbs = @("KB2267602", "KB890830", "KB4052623")
    $candidateList = New-Object System.Collections.Generic.List[PSCustomObject]
    $seenReqKbs = @{}

    foreach ($u in $flatUpdates) {
        if (-not $u) { continue }
        if (Test-IsDriverUpdate -UpdateItem $u) { continue }

        $kbId = Get-UpdateKbArticleId -UpdateItem $u
        if (-not $kbId) { continue }
        if ($kbId -in $skipKbs) { continue }
        if ($seenReqKbs.ContainsKey($kbId)) { continue }

        $seenReqKbs[$kbId] = $true
        $candidateList.Add([PSCustomObject]@{
            KbId   = $kbId
            Update = $u
            Title  = [string]$u.Title
        })
    }

    if ($candidateList.Count -eq 0) {
        return
    }

    $currBuild = Get-CurrentWindowsBuildNumber
    $smbCtx = @{ Connected = $false; UncShare = $null; UpdatesDir = $null }
    try {
        $smbCtx = Connect-ServisNasUpdatesShare -CreateUpdatesDir
        $hubUrl = Get-WisUpdateHubEndpoint

        if (-not $smbCtx.Connected -and -not $hubUrl) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Export-ServisWindowsUpdates: Ni NAS SMB ni ServiceHub nisu dostupni. Preskacem kesiranje zakrpi." -Level "INFO" -Component "UpdateCache"
            }
            return
        }

        $targetUpdatesDir = $smbCtx.UpdatesDir
        $cachedKbs = @{}

        if (-not $Force) {
            if ($smbCtx.Connected -and $targetUpdatesDir -and (Test-Path $targetUpdatesDir -ErrorAction SilentlyContinue)) {
                $existingFiles = Get-ChildItem -Path $targetUpdatesDir -File -ErrorAction SilentlyContinue | Where-Object {
                    $_.Extension -in @('.msu', '.cab')
                }
                foreach ($ef in $existingFiles) {
                    if ($ef.Name -match '(?i)(KB\d{5,8})') {
                        $cachedKbs[$matches[1].ToUpper()] = $true
                    }
                }
            }

            if ($hubUrl) {
                try {
                    $statusUri = if (-not [string]::IsNullOrWhiteSpace($currBuild)) {
                        "$hubUrl/api/updates/status?os_build=$([System.Uri]::EscapeDataString($currBuild))"
                    } else {
                        "$hubUrl/api/updates/status"
                    }
                    $hubStatus = Invoke-RestMethod -Uri $statusUri -Method Get -TimeoutSec 10 -ErrorAction Stop
                    if ($hubStatus -and $hubStatus.kb_list) {
                        foreach ($hk in $hubStatus.kb_list) {
                            $hNorm = ([string]$hk).Trim().ToUpper()
                            if ($hNorm) { $cachedKbs[$hNorm] = $true }
                        }
                    }
                    if ($hubStatus -and $hubStatus.packages) {
                        foreach ($hp in $hubStatus.packages) {
                            if ($hp.kb) {
                                $cachedKbs[([string]$hp.kb).Trim().ToUpper()] = $true
                            } elseif ($hp.filename -match '(?i)(KB\d{5,8})') {
                                $cachedKbs[$matches[1].ToUpper()] = $true
                            }
                        }
                    }
                } catch {}
            }
        }

        $missingItems = @($candidateList | Where-Object { $Force -or -not $cachedKbs.ContainsKey($_.KbId) })
        if ($missingItems.Count -eq 0) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Export-ServisWindowsUpdates: Sve obradjene zakrpe ($($candidateList.Count)) vec postoje u NAS kesu. Nema potrebe za ponovnim prenosom." -Level "INFO" -Component "UpdateCache"
            }
            return
        }

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Export-ServisWindowsUpdates: Pokrecem arhiviranje $($missingItems.Count) novih Windows Update zakrpi na NAS..." -Level "STEP" -Component "UpdateCache"
        }

        $sdDownloadRoot = "C:\Windows\SoftwareDistribution\Download"
        $sdFiles = @()
        if (Test-Path $sdDownloadRoot -ErrorAction SilentlyContinue) {
            $sdFiles = @(Get-ChildItem -Path $sdDownloadRoot -Recurse -File -ErrorAction SilentlyContinue | Where-Object {
                ($_.Extension -eq ".msu" -or $_.Extension -eq ".cab") -and $_.Length -gt 65536 -and ($_.Name -notmatch '(?i)^wsusscan\.cab$')
            })
        }

        foreach ($item in $missingItems) {
            $kbId = $item.KbId
            $kbNum = $kbId -replace '(?i)^KB', ''
            $uObj = $item.Update
            $archivedThisKb = $false

            # Prikupi URL-ove i imena iz BundledUpdates -> DownloadContents
            $directUrls = New-Object System.Collections.Generic.List[string]
            $expectedNames = New-Object System.Collections.Generic.List[string]
            try {
                if ($uObj.DownloadContents) {
                    foreach ($dc in $uObj.DownloadContents) {
                        if ($dc.DownloadUrl) {
                            $dUrl = [string]$dc.DownloadUrl
                            if ($dUrl -match '(?i)\.(msu|cab)(\?|$)' -and $dUrl -notmatch '(?i)wsusscan\.cab') {
                                if (-not $directUrls.Contains($dUrl)) { $directUrls.Add($dUrl) }
                                $leaf = ([string]($dUrl -split '\?')[0] -split '/')[-1].ToLower()
                                if ($leaf -and -not $expectedNames.Contains($leaf)) { $expectedNames.Add($leaf) }
                            }
                        }
                    }
                }
                if ($uObj.BundledUpdates) {
                    foreach ($bu in $uObj.BundledUpdates) {
                        if ($bu.DownloadContents) {
                            foreach ($dc in $bu.DownloadContents) {
                                if ($dc.DownloadUrl) {
                                    $dUrl = [string]$dc.DownloadUrl
                                    if ($dUrl -match '(?i)\.(msu|cab)(\?|$)' -and $dUrl -notmatch '(?i)wsusscan\.cab') {
                                        if (-not $directUrls.Contains($dUrl)) { $directUrls.Add($dUrl) }
                                        $leaf = ([string]($dUrl -split '\?')[0] -split '/')[-1].ToLower()
                                        if ($leaf -and -not $expectedNames.Contains($leaf)) { $expectedNames.Add($leaf) }
                                    }
                                }
                            }
                        }
                    }
                }
            } catch {}

            # 1) Lokalni WUA cache u C:\Windows\SoftwareDistribution\Download
            $matchedLocalFiles = @($sdFiles | Where-Object {
                $fnLow = $_.Name.ToLower()
                ($fnLow -match "(?i)$kbId") -or
                ($fnLow -match "(?i)windows[^/\\]*$kbNum") -or
                ($expectedNames.Contains($fnLow)) -or
                ($_.Directory.FullName -match "(?i)$kbId")
            } | Sort-Object -Property @(
                @{ Expression = { if ($_.Extension -eq ".msu") { 0 } else { 1 } } },
                @{ Expression = { -$_.Length } }
            ))

            if ($matchedLocalFiles.Count -gt 0) {
                $localSrc = $matchedLocalFiles[0]
                $cleanExt = $localSrc.Extension.ToLower()
                $destName = if ($localSrc.Name -match "(?i)$kbId") {
                    ($localSrc.Name -replace '[^a-zA-Z0-9._-]', '_')
                } else {
                    "Windows11.0-$kbId-x64$cleanExt"
                }

                if ($smbCtx.Connected -and $targetUpdatesDir) {
                    try {
                        if (-not (Test-Path $targetUpdatesDir -ErrorAction SilentlyContinue)) {
                            New-Item -Path $targetUpdatesDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                        }
                        $smbDest = Join-Path $targetUpdatesDir $destName
                        Copy-Item -Path $localSrc.FullName -Destination $smbDest -Force -ErrorAction Stop
                        $archivedThisKb = $true
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Export-ServisWindowsUpdates: Zakrpa $kbId ($destName) sacuvana na NAS iz lokalnog WUA kesa." -Level "SUCCESS" -Component "UpdateCache"
                        }
                    } catch {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Export-ServisWindowsUpdates: Neuspelo SMB kopiranje $destName ($($_.Exception.Message))." -Level "WARN" -Component "UpdateCache"
                        }
                    }
                }

                if (-not $archivedThisKb -and $hubUrl) {
                    if (Send-UpdatePackageToServisHub -HubUrl $hubUrl -FilePath $localSrc.FullName -Filename $destName -KbId $kbId -OsBuild $currBuild) {
                        $archivedThisKb = $true
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Export-ServisWindowsUpdates: Zakrpa $kbId ($destName) uploadovana na ServiceHub iz lokalnog WUA kesa." -Level "SUCCESS" -Component "UpdateCache"
                        }
                    }
                }
            }

            # 2) Direktni DownloadContents.DownloadUrl (.msu / .cab)
            if (-not $archivedThisKb -and $directUrls.Count -gt 0) {
                $orderedDirect = @($directUrls | Sort-Object -Property @(
                    @{ Expression = { if ($_ -match '(?i)\.msu(\?|$)') { 0 } else { 1 } } }
                ))

                foreach ($dUrl in $orderedDirect) {
                    $ext = if ($dUrl -match '(?i)\.cab(\?|$)') { ".cab" } else { ".msu" }
                    $destName = "Windows11.0-$kbId-x64$ext"
                    $tempPkgPath = Join-Path $env:TEMP $destName

                    if (Receive-UpdateFileFromUrl -Url $dUrl -DestinationPath $tempPkgPath -TimeoutMs 600000 -MinBytes 65536) {
                        try {
                            if ($smbCtx.Connected -and $targetUpdatesDir) {
                                if (-not (Test-Path $targetUpdatesDir -ErrorAction SilentlyContinue)) {
                                    New-Item -Path $targetUpdatesDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                                }
                                $smbDest = Join-Path $targetUpdatesDir $destName
                                Copy-Item -Path $tempPkgPath -Destination $smbDest -Force -ErrorAction Stop
                                $archivedThisKb = $true
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Export-ServisWindowsUpdates: Zakrpa $kbId ($destName) preuzeta sa direktnog CDN linka i sacuvana na NAS." -Level "SUCCESS" -Component "UpdateCache"
                                }
                            } elseif ($hubUrl) {
                                if (Send-UpdatePackageToServisHub -HubUrl $hubUrl -FilePath $tempPkgPath -Filename $destName -KbId $kbId -OsBuild $currBuild) {
                                    $archivedThisKb = $true
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "Export-ServisWindowsUpdates: Zakrpa $kbId ($destName) preuzeta sa CDN linka i uploadovana na ServiceHub." -Level "SUCCESS" -Component "UpdateCache"
                                    }
                                }
                            }
                        } catch {} finally {
                            if (Test-Path $tempPkgPath) {
                                Remove-Item -Path $tempPkgPath -Force -ErrorAction SilentlyContinue
                            }
                        }
                    }
                    if ($archivedThisKb) { break }
                }
            }

            # 3) Fallback za UUP kumulativne zakrpe bez standalone paketa -> Microsoft Update Catalog
            if (-not $archivedThisKb) {
                if ($smbCtx.Connected -and $targetUpdatesDir) {
                    $savedCatPath = Save-UpdatePackageFromMsCatalog -KbId $kbId -DestinationDir $targetUpdatesDir -PreferredTitle $item.Title
                    if ($savedCatPath) {
                        $archivedThisKb = $true
                    }
                }

                if (-not $archivedThisKb -and $hubUrl) {
                    try {
                        $bodyJson = (@{ kb = $kbId; title = $item.Title; os_build = $currBuild } | ConvertTo-Json -Compress)
                        $cacheResp = Invoke-RestMethod -Uri "$hubUrl/api/updates/cache-kb" -Method Post -Body $bodyJson -ContentType "application/json; charset=utf-8" -TimeoutSec 240 -ErrorAction Stop
                        if ($cacheResp -and ($cacheResp.status -eq "cached" -or $cacheResp.success)) {
                            $archivedThisKb = $true
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "Export-ServisWindowsUpdates: ServiceHub uspesno kesirao $kbId iz Microsoft Catalog-a." -Level "SUCCESS" -Component "UpdateCache"
                            }
                        }
                    } catch {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Export-ServisWindowsUpdates: ServiceHub cache-kb za $kbId nije uspeo ($($_.Exception.Message)). Pokusavam direktno iz Kataloga..." -Level "INFO" -Component "UpdateCache"
                        }
                    }

                    if (-not $archivedThisKb) {
                        $localCatDir = Join-Path $env:TEMP "WisUpdateExport"
                        $localCatPath = Save-UpdatePackageFromMsCatalog -KbId $kbId -DestinationDir $localCatDir -PreferredTitle $item.Title
                        if ($localCatPath) {
                            try {
                                $catLeaf = Split-Path $localCatPath -Leaf
                                if (Send-UpdatePackageToServisHub -HubUrl $hubUrl -FilePath $localCatPath -Filename $catLeaf -KbId $kbId -OsBuild $currBuild) {
                                    $archivedThisKb = $true
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "Export-ServisWindowsUpdates: Zakrpa $kbId ($catLeaf) preuzeta iz Microsoft Catalog-a i uploadovana na ServiceHub." -Level "SUCCESS" -Component "UpdateCache"
                                    }
                                }
                            } finally {
                                if (Test-Path $localCatPath) {
                                    Remove-Item -Path $localCatPath -Force -ErrorAction SilentlyContinue
                                }
                            }
                        }
                    }
                }
            }

            if (-not $archivedThisKb -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
                Write-ServisLog "Export-ServisWindowsUpdates: Za zakrpu $kbId ($($item.Title)) trenutno nije pronadjen samostalni .msu/.cab paket." -Level "INFO" -Component "UpdateCache"
            }
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Export-ServisWindowsUpdates: Upozorenje tokom arhiviranja zakrpi na NAS: $($_.Exception.Message)" -Level "WARN" -Component "UpdateCache"
        }
    } finally {
        if ($smbCtx.Connected) {
            Disconnect-ServisNasUpdatesShare -UncShare $smbCtx.UncShare
        }
    }
}

function Test-WisDeviceManagerReadyForHarvest {
    <#
    .SYNOPSIS
        Proverava da li je Device Manager bez kriticnih ne-virtualnih PnP gresaka ili GenericDisplayDriver pre berbe drajvera.
    #>
    [CmdletBinding()]
    param()

    if (-not (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue)) {
        return @{
            Ready    = $true
            Problems = @()
            Reason   = "Test-WisDeviceManagerClean nije ucitan"
        }
    }

    $dmCheck = Test-WisDeviceManagerClean
    if (-not $dmCheck) {
        return @{
            Ready    = $false
            Problems = @()
            Reason   = "Test-WisDeviceManagerClean nije vratio rezultat"
        }
    }

    $realProblems = @($dmCheck.ProblemDevices | Where-Object {
        $_.Type -eq "GenericDisplayDriver" -or ($_.DeviceID -notmatch '(?i)^(SWD\\DRIVERENUM|ROOT\\)')
    })
    $isReady = [bool]($dmCheck.Clean -or $realProblems.Count -eq 0)
    return @{
        Ready    = $isReady
        Problems = $realProblems
        Reason   = "$($dmCheck.Reason)"
    }
}

function Get-WisActiveOemDriverPackages {
    <#
    .SYNOPSIS
        IMP-113: Prikuplja iskljucivo aktivne oem*.inf pakete vezane za prisutne PnP uredjaje
        (+ povezane DCH Extension/SoftwareComponent INF-ove), uz strogu blokadu Class=Firmware
        i firmware/CFU obrazaca i evidentiranje os_build metapodatka.
    #>
    [CmdletBinding()]
    param(
        [object[]]$PnpEntities = $null,
        [object[]]$SignedDrivers = $null,
        [string]$InfRootDir = "",
        [string]$OsBuild = ""
    )

    $effectiveInfRoot = if (-not [string]::IsNullOrWhiteSpace($InfRootDir)) {
        $InfRootDir
    } elseif (-not [string]::IsNullOrWhiteSpace($env:SystemRoot)) {
        Join-Path $env:SystemRoot "INF"
    } else {
        "C:\Windows\INF"
    }
    $effectiveBuild = if (-not [string]::IsNullOrWhiteSpace($OsBuild)) { $OsBuild.Trim() } else { Get-CurrentWindowsBuildNumber }

    $allPnp = @()
    if ($null -ne $PnpEntities) {
        $allPnp = @($PnpEntities)
    } else {
        try { $allPnp = @(Get-CimInstance Win32_PnPEntity -ErrorAction Stop) } catch {
            try { $allPnp = @(Get-WmiObject Win32_PnPEntity -ErrorAction SilentlyContinue) } catch {}
        }
    }

    $allSigned = @()
    if ($null -ne $SignedDrivers) {
        $allSigned = @($SignedDrivers)
    } else {
        try { $allSigned = @(Get-CimInstance Win32_PnPSignedDriver -ErrorAction Stop) } catch {
            try { $allSigned = @(Get-WmiObject Win32_PnPSignedDriver -ErrorAction SilentlyContinue) } catch {}
        }
    }

    $presentDevIds = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $presentHwids = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($p in $allPnp) {
        if (-not $p -or [string]::IsNullOrWhiteSpace([string]$p.DeviceID)) { continue }
        $pId = ([string]$p.DeviceID).Trim()
        $pCls = if ($p.PNPClass) { ([string]$p.PNPClass).Trim() } else { "" }
        if ($pCls -in @('Printer', 'PrintQueue', 'SoftwareDevice')) { continue }
        # Zadrzi fizicke prisutne uredjaje + SWC/HDAUDIO/INTELAUDIO/HID DCH child komponente
        if ($pId -match '^(?i)ROOT\\') { continue }
        if ($pId -match '^(?i)SWD\\' -and $pCls -notin @('Extension', 'SoftwareComponent', 'AudioProcessingObject', 'MEDIA')) { continue }
        [void]$presentDevIds.Add($pId)
        if ($p.HardwareID) {
            foreach ($ph in @($p.HardwareID)) {
                if (-not [string]::IsNullOrWhiteSpace([string]$ph)) {
                    [void]$presentHwids.Add(([string]$ph).Trim())
                }
            }
        }
    }

    $activeInfs = @{}
    $blockedFirmwareCount = 0

    foreach ($sd in $allSigned) {
        if (-not $sd -or [string]::IsNullOrWhiteSpace([string]$sd.InfName)) { continue }
        $infName = ([string]$sd.InfName).Trim()
        if ($infName -notmatch '(?i)^oem\d+\.inf$') { continue }
        if ($infName -ieq "prnms009.inf") { continue }

        $sdDevId = if ($sd.DeviceID) { ([string]$sd.DeviceID).Trim() } else { "" }
        $sdClass = if ($sd.DeviceClass) { ([string]$sd.DeviceClass).Trim() } else { "" }
        $sdHwid = if ($sd.HardWareID) { ([string]$sd.HardWareID).Trim() } else { "" }

        # Provera da li je drajver vezan za prisutan uredjaj ili aktivnu DCH Extension/SoftwareComponent komponentu
        $isDchSupport = ($sdClass -in @('Extension', 'SoftwareComponent', 'AudioProcessingObject')) -or ($sdDevId -match '^(?i)SWC\\')
        $isPresentBound = $false
        if ($presentDevIds.Count -eq 0) {
            # Fallback ako Win32_PnPEntity nije vratio zapise: prihvati sve oem*.inf sa DeviceID van ROOT/SWD
            $isPresentBound = (-not [string]::IsNullOrWhiteSpace($sdDevId)) -and ($sdDevId -notmatch '^(?i)ROOT\\')
        } else {
            if (-not [string]::IsNullOrWhiteSpace($sdDevId) -and $presentDevIds.Contains($sdDevId)) {
                $isPresentBound = $true
            } elseif ($isDchSupport -and (-not [string]::IsNullOrWhiteSpace($sdDevId) -or (-not [string]::IsNullOrWhiteSpace($sdHwid) -and $presentHwids.Contains($sdHwid)))) {
                $isPresentBound = $true
            }
        }
        if (-not $isPresentBound) { continue }

        $infFullPath = Join-Path $effectiveInfRoot $infName
        if (Test-WisFirmwareOrCfuInf -InfPath $infFullPath -InfName $infName -DriverClass $sdClass) {
            $blockedFirmwareCount++
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[FIRMWARE_BLOCK] ActiveDeltaHarvest: blokiram Firmware/CFU paket pri berbi: $infName (Class=$sdClass, Device=$sdDevId)" -Level "INFO" -Component "DriverHarvest"
            }
            continue
        }

        $infKey = $infName.ToLowerInvariant()
        if (-not $activeInfs.ContainsKey($infKey)) {
            $sha = ""
            if (Test-Path -LiteralPath $infFullPath -PathType Leaf -ErrorAction SilentlyContinue) {
                try { $sha = (Get-FileHash -LiteralPath $infFullPath -Algorithm SHA256 -ErrorAction SilentlyContinue).Hash } catch {}
            }
            $hwidList = [System.Collections.Generic.List[string]]::new()
            if (-not [string]::IsNullOrWhiteSpace($sdHwid)) { [void]$hwidList.Add($sdHwid) }
            $activeInfs[$infKey] = [ordered]@{
                inf_name     = $infName
                driver_ver   = if ($sd.DriverVersion) { ([string]$sd.DriverVersion).Trim() } else { "" }
                driver_class = $sdClass
                hwids        = $hwidList
                sha256       = $sha
                os_build     = $effectiveBuild
            }
        } else {
            if (-not [string]::IsNullOrWhiteSpace($sdHwid) -and -not $activeInfs[$infKey].hwids.Contains($sdHwid)) {
                [void]$activeInfs[$infKey].hwids.Add($sdHwid)
            }
        }
    }

    # Dodatno prikupi povezane DCH Extension/SoftwareComponent oem*.inf iz C:\Windows\INF koji dele aktivne HWID-ove
    if ($presentHwids.Count -gt 0 -and (Test-Path -LiteralPath $effectiveInfRoot -PathType Container -ErrorAction SilentlyContinue)) {
        try {
            $oemInfFiles = @(Get-ChildItem -LiteralPath $effectiveInfRoot -Filter "oem*.inf" -File -ErrorAction SilentlyContinue)
            foreach ($oFile in $oemInfFiles) {
                $oKey = $oFile.Name.ToLowerInvariant()
                if ($activeInfs.ContainsKey($oKey)) { continue }
                try {
                    $oTxt = [System.IO.File]::ReadAllText($oFile.FullName)
                    if ([string]::IsNullOrWhiteSpace($oTxt)) { continue }
                    if ($oTxt -notmatch '(?mi)^\s*Class\s*=\s*(Extension|SoftwareComponent)\b') { continue }
                    if (Test-WisFirmwareOrCfuInf -InfPath $oFile.FullName -InfName $oFile.Name -InfContent $oTxt) {
                        $blockedFirmwareCount++
                        continue
                    }
                    $matchedDchHwids = [System.Collections.Generic.List[string]]::new()
                    foreach ($phw in $presentHwids) {
                        if ($phw.Length -ge 12 -and $oTxt.IndexOf($phw, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
                            [void]$matchedDchHwids.Add($phw)
                        }
                    }
                    if ($matchedDchHwids.Count -gt 0) {
                        $dchVer = ""
                        if ($oTxt -match '(?mi)^\s*DriverVer\s*=\s*[^,\r\n]+,\s*([0-9\.]+)') { $dchVer = $matches[1].Trim() }
                        $dchCls = if ($oTxt -match '(?mi)^\s*Class\s*=\s*([^\r\n;#]+)') { $matches[1].Trim() } else { "Extension" }
                        $dchSha = ""
                        try { $dchSha = (Get-FileHash -LiteralPath $oFile.FullName -Algorithm SHA256 -ErrorAction SilentlyContinue).Hash } catch {}
                        $activeInfs[$oKey] = [ordered]@{
                            inf_name     = $oFile.Name
                            driver_ver   = $dchVer
                            driver_class = $dchCls
                            hwids        = $matchedDchHwids
                            sha256       = $dchSha
                            os_build     = $effectiveBuild
                        }
                    }
                } catch {}
            }
        } catch {}
    }

    $outList = [System.Collections.Generic.List[object]]::new()
    foreach ($k in ($activeInfs.Keys | Sort-Object)) {
        $entry = $activeInfs[$k]
        [void]$outList.Add([ordered]@{
            inf_name     = [string]$entry.inf_name
            driver_ver   = [string]$entry.driver_ver
            driver_class = [string]$entry.driver_class
            hwids        = @($entry.hwids)
            sha256       = [string]$entry.sha256
            os_build     = [string]$entry.os_build
        })
    }

    if ($blockedFirmwareCount -gt 0 -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
        Write-ServisLog "[IMP-113] ActiveDeltaHarvest: izabrano $($outList.Count) aktivnih oem*.inf paketa (OSBuild=$effectiveBuild), blokirano $blockedFirmwareCount Firmware/CFU paketa." -Level "INFO" -Component "DriverHarvest"
    }

    return @($outList)
}

function Export-ServisHardwareDrivers {
    <#
    .SYNOPSIS
        Izvozi sve instalirane hardverske drajvere racunara i arhivira ih na centralni NAS po modelu.
    .DESCRIPTION
        Cita konfiguraciju iz [ServisNas] u Wifi-Servis.ini. Proverava postojanje i deduplikaciju
        drajvera na NAS-u (ako folder za model vec sadrzi >= 3 .inf fajla, preskace arhiviranje radi ustede vremena i protoka).
        Ukoliko folder ne postoji ili je prazan, ekstrahuje drajvere preko dism.exe ili pnputil.exe,
        kopira kompletne drajverske podfoldere u Drivers\Harvested\Models\<Model>, a mrezne drajvere (Class=Net)
        paralelno sinhronizuje i u Drivers\Harvested\Net\<Model> radi maksimalne kompatibilnosti sa ADR-0027.
    #>
    [CmdletBinding()]
    param(
        [string]$HarvestMode = "",
        [switch]$Force
    )
    $tempExportDir = $null
    $tarPath = $null
    $uncShare = $null
    $smbMapped = $false
    $destTarTmp = $null

    try {
        # 1. Citanje konfiguracije iz Wifi-Servis.ini i ServiceHub fallback opcije
        $nas = Get-ServisNasSettings
        if (-not $nas -or $nas.Enabled -ne "1") {
            return
        }

        $cleanModel = Get-CleanComputerModel
        $effectiveHarvestMode = if ($HarvestMode) { $HarvestMode } elseif ($nas.HarvestMode) { $nas.HarvestMode } else { "All" }
        if ((Test-IsGenericComputerModel -CleanModel $cleanModel) -and $effectiveHarvestMode -ne "NetOnly") {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Export-ServisHardwareDrivers: Detektovan genericki model ($cleanModel) - preskacem arhiviranje u <Model>.tar i Models\$cleanModel radi sprecavanja mesanja drajvera." -Level "INFO" -Component "DriverHarvest"
            }
            return
        }
        if (-not $Force -and $effectiveHarvestMode -ne "NetOnly" -and (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue)) {
            $harvestDmGuard = Test-WisDeviceManagerReadyForHarvest
            if (-not $harvestDmGuard.Ready) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Export-ServisHardwareDrivers: Blokiram berbu <Model>.tar ($cleanModel) jer Device Manager ima $($harvestDmGuard.Problems.Count) kriticnih PnP/GPU problema ($($harvestDmGuard.Reason))." -Level "WARN" -Component "DriverHarvest"
                }
                return
            }
        }
        $hubUrl = Get-WisUpdateHubEndpoint
        $smbReady = $false

        # 2. Provera mrezne dostupnosti NAS hosta i povezivanje na share (ShareName / Servis / WIS)
        if (-not [string]::IsNullOrWhiteSpace($nas.NasHost) -and (Test-NasHostOnline -NasHost $nas.NasHost)) {
            $smbCtx = Connect-ServisNasUpdatesShare -Subfolder "Drivers"
            if ($smbCtx -and $smbCtx.Connected -and -not [string]::IsNullOrWhiteSpace($smbCtx.UncShare)) {
                $uncShare = $smbCtx.UncShare
                $smbMapped = $true
                $smbReady = $true
            } elseif (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Export-ServisHardwareDrivers: Nije moguce mapirati NAS share na $($nas.NasHost). Proveravam ServiceHub HTTP upload..." -Level "WARN" -Component "DriverHarvest"
            }
        } elseif (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Export-ServisHardwareDrivers: NAS server $($nas.NasHost) nije dostupan preko SMB. Proveravam ServiceHub HTTP upload..." -Level "INFO" -Component "DriverHarvest"
        }

        if (-not $smbReady -and (-not $hubUrl -or $effectiveHarvestMode -eq "NetOnly")) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Export-ServisHardwareDrivers: Ni NAS SMB ($($nas.NasHost)) ni ServiceHub HTTP model-pack upload nisu dostupni. Preskacem arhiviranje." -Level "INFO" -Component "DriverHarvest"
            }
            return
        }

        $nasModelDest = $null
        $nasArchiveTar = $null
        $nasArchivesDirBase = $null
        if ($smbReady) {
            $driversSub = if (-not [string]::IsNullOrWhiteSpace($nas.DriversSubDir) -and $nas.DriversSubDir.Trim() -ne "Drivers") {
                $nas.DriversSubDir.Trim()
            } else {
                "Drivers\Harvested\Models"
            }
            $nasServisRoot = if (-not [string]::IsNullOrWhiteSpace($nas.NasHost)) { "\\$($nas.NasHost)\Servis" } else { $uncShare }
            if ($uncShare -match '^(?i)\\\\[^\\]+\\Servis$') {
                $nasServisRoot = $uncShare
            } elseif ($nasServisRoot -and -not (Test-Path $nasServisRoot -ErrorAction SilentlyContinue)) {
                $uArgS = if ($nas.Username -and $nas.Username -match "\\") { $nas.Username } else { "$($nas.NasHost)\$($nas.Username)" }
                if (-not [string]::IsNullOrWhiteSpace($nas.Password)) {
                    & net.exe use $nasServisRoot $nas.Password "/user:$uArgS" /persistent:no >$null 2>&1
                } else {
                    & net.exe use $nasServisRoot '""' /user:guest /persistent:no >$null 2>&1
                }
            }
            $nasModelDest = Join-Path $nasServisRoot (Join-Path $driversSub $cleanModel)
            $nasArchivesDirBase = Join-Path $nasServisRoot "Drivers\Harvested\Archives"
            $nasArchiveTar = Join-Path $nasArchivesDirBase "$cleanModel.tar"
        }

        # Provera postojanja i deduplikacije (limit podignut na 5.0 GB jer realne OEM arhive iznose 1.8-3.2 GB)
        $maxHealthyTarBytes = [long]5368709120  # 5.0 GB
        $harvestLockPath = $null
        $ownsHarvestLock = $false
        if ($smbReady -and $effectiveHarvestMode -ne "NetOnly") {
            $nasArchivesDirPre = if ($nasArchivesDirBase) { $nasArchivesDirBase } else { Join-Path $uncShare "Drivers\Harvested\Archives" }
            $harvestLockPath = Join-Path $nasArchivesDirPre "$cleanModel.harvest.lock"
            if (-not $Force -and (Test-Path -LiteralPath $harvestLockPath -ErrorAction SilentlyContinue)) {
                try {
                    $lkItem = Get-Item -LiteralPath $harvestLockPath -ErrorAction SilentlyContinue
                    if ($lkItem -and (([datetime]::Now - $lkItem.LastWriteTime).TotalMinutes -lt 30)) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Export-ServisHardwareDrivers: Drugi racunar vec vrsi berbu drajvera za model $cleanModel (aktivan lock). Preskacem paralelni izvoz." -Level "INFO" -Component "DriverHarvest"
                        }
                        return
                    } elseif ($lkItem) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Export-ServisHardwareDrivers: Uklanjam bajati lock za model $cleanModel (starost >= 30 min) i bajate .tar.tmp.* fajlove." -Level "WARN" -Component "DriverHarvest"
                        }
                        Remove-Item -LiteralPath $harvestLockPath -Force -ErrorAction SilentlyContinue
                    }
                } catch {}
            }
            try {
                if (Test-Path -LiteralPath $nasArchivesDirPre -ErrorAction SilentlyContinue) {
                    $staleTmps = Get-ChildItem -LiteralPath $nasArchivesDirPre -Filter "$cleanModel.tar.tmp.*" -File -ErrorAction SilentlyContinue
                    foreach ($stTmp in $staleTmps) {
                        if (([datetime]::Now - $stTmp.LastWriteTime).TotalMinutes -ge 30) {
                            Remove-Item -LiteralPath $stTmp.FullName -Force -ErrorAction SilentlyContinue
                        }
                    }
                }
            } catch {}
        }

        if (-not $Force) {
            if ($smbReady) {
                try {
                    if ($effectiveHarvestMode -ne "NetOnly" -and (Test-Path $nasArchiveTar -ErrorAction SilentlyContinue)) {
                        $tarInfo = Get-Item -LiteralPath $nasArchiveTar -ErrorAction SilentlyContinue
                        if ($tarInfo -and $tarInfo.Length -ge 1048576 -and $tarInfo.Length -le $maxHealthyTarBytes) {
                            $tarMb = [math]::Round($tarInfo.Length / 1MB, 1)
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "Single-stream arhiva drajvera za model $cleanModel vec postoji na NAS serveru ($tarMb MB u $nasArchiveTar). Preskacem ponovni izvoz (deduplikacija)." -Level "INFO" -Component "DriverHarvest"
                            }
                            return
                        }
                    }
                    if (Test-Path $nasModelDest -ErrorAction SilentlyContinue) {
                        $existingInfs = @(Get-ChildItem -Path $nasModelDest -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue)
                        $archiveOk = ($effectiveHarvestMode -eq "NetOnly")
                        if (-not $archiveOk -and (Test-Path $nasArchiveTar -ErrorAction SilentlyContinue)) {
                            $tarInfo2 = Get-Item -LiteralPath $nasArchiveTar -ErrorAction SilentlyContinue
                            $archiveOk = ($tarInfo2 -and $tarInfo2.Length -ge 1048576 -and $tarInfo2.Length -le $maxHealthyTarBytes)
                        }
                        if ($existingInfs.Count -ge 3 -and $archiveOk) {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "Drajveri za model $cleanModel vec postoje na NAS serveru ($($existingInfs.Count) .inf paketa u $nasModelDest). Preskacem ponovni upload (deduplikacija)." -Level "INFO" -Component "DriverHarvest"
                            }
                            return
                        }
                    }
                } catch {}
            } elseif ($hubUrl -and $effectiveHarvestMode -ne "NetOnly") {
                try {
                    $packStatusUri = "$hubUrl/api/drivers/model-pack/status?model=$([System.Uri]::EscapeDataString($cleanModel))"
                    $packSt = Invoke-RestMethod -Uri $packStatusUri -Method Get -TimeoutSec 10 -ErrorAction Stop
                    if ($packSt -and $packSt.available -and (-not $packSt.size_mb -or [double]$packSt.size_mb -le 5120)) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Arhiva drajvera za model $cleanModel vec postoji na ServiceHub-u ($($packSt.size_mb) MB). Preskacem ponovni izvoz (deduplikacija)." -Level "INFO" -Component "DriverHarvest"
                        }
                        return
                    }
                } catch {}
            }
        }

        if ($smbReady -and $harvestLockPath) {
            try {
                $lkDir = Split-Path -Path $harvestLockPath -Parent
                if ($lkDir -and -not (Test-Path -LiteralPath $lkDir)) {
                    New-Item -Path $lkDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                }
                Set-Content -LiteralPath $harvestLockPath -Value "$($env:COMPUTERNAME)|$PID|$(Get-Date -Format 'o')" -Encoding UTF8 -Force -ErrorAction SilentlyContinue
                $ownsHarvestLock = $true
            } catch {}
        }

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Zapocinjem automatsku berbu hardverskih drajvera (Rezim: $effectiveHarvestMode) za model: $cleanModel..." -Level "STEP" -Component "DriverHarvest"
        }
        if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
            Show-ServisDashboard -LiveStatus "Izvozim hardverske drajvere za model $cleanModel ka NAS-u..."
        }

        # 5. Privremeni direktorijum za lokalnu ekstrakciju (IMP-113: cist aktivni OEM izvoz umesto celog DriverStore-a)
        $tempExportDir = Join-Path $env:TEMP "WIS_DriverExport_$([guid]::NewGuid().ToString('N'))"
        New-Item -Path $tempExportDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null

        $currHarvestBuild = Get-CurrentWindowsBuildNumber
        $activeOemPkgs = @(Get-WisActiveOemDriverPackages -OsBuild $currHarvestBuild)
        $exportedActiveCount = 0
        foreach ($aPkg in $activeOemPkgs) {
            $oemInfName = [string]$aPkg.inf_name
            if ($oemInfName -notmatch '(?i)^oem\d+\.inf$') { continue }
            $subOut = Join-Path $tempExportDir ([System.IO.Path]::GetFileNameWithoutExtension($oemInfName))
            if (-not (Test-Path -LiteralPath $subOut -ErrorAction SilentlyContinue)) {
                New-Item -Path $subOut -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
            }
            try {
                & pnputil.exe /export-driver "$oemInfName" "$subOut" >$null 2>&1
                if ($LASTEXITCODE -eq 0) { $exportedActiveCount++ }
            } catch {}
        }

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "[IMP-113] Export-ServisHardwareDrivers ($cleanModel): aktivni OEM izvoz zavrsen ($exportedActiveCount/$($activeOemPkgs.Count) aktivnih oem*.inf paketa, OSBuild=$currHarvestBuild; bez punog dism DriverStore dump-a)." -Level "INFO" -Component "DriverHarvest"
        }

        # IMP-113: Stroga post-export blokada Class=Firmware i poznatih firmware/CFU INF obrazaca pre pakovanja
        try {
            $postExportInfs = @(Get-ChildItem -LiteralPath $tempExportDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue)
            $prunedFwCount = 0
            foreach ($peInf in $postExportInfs) {
                if (Test-WisFirmwareOrCfuInf -InfPath $peInf.FullName -InfName $peInf.Name) {
                    $fwParent = $peInf.DirectoryName
                    if ($fwParent -and ($fwParent -ne $tempExportDir) -and (Test-Path -LiteralPath $fwParent -ErrorAction SilentlyContinue)) {
                        Remove-Item -LiteralPath $fwParent -Recurse -Force -ErrorAction SilentlyContinue
                    } elseif (Test-Path -LiteralPath $peInf.FullName -ErrorAction SilentlyContinue) {
                        Remove-Item -LiteralPath $peInf.FullName -Force -ErrorAction SilentlyContinue
                    }
                    $prunedFwCount++
                }
            }
            if ($prunedFwCount -gt 0 -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
                Write-ServisLog "[FIRMWARE_BLOCK] Export-ServisHardwareDrivers ($cleanModel): uklonjeno $prunedFwCount Firmware/CFU paketa pre pakovanja." -Level "INFO" -Component "DriverHarvest"
            }
        } catch {}

        # 6. Ciscenje duplikata i tudjih OEM HDX varijanti iz tempExportDir pre skeniranja
        try {
            $exportDirs = @(Get-ChildItem -Path $tempExportDir -Directory -ErrorAction SilentlyContinue)
            if ($exportDirs.Count -gt 0) {
                $hostMfgUpper = ""
                try {
                    $csMfg = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
                    if ($csMfg -and $csMfg.Manufacturer) { $hostMfgUpper = $csMfg.Manufacturer.ToUpperInvariant() }
                } catch {}

                $hdxCount = @($exportDirs | Where-Object { $_.Name -match '(?i)^hdx.*\.inf_' }).Count
                $prunedForeignCount = 0
                if ($hdxCount -gt 10) {
                    $foreignOemTokens = New-Object System.Collections.Generic.List[string]
                    foreach ($tok in @("acer", "asus", "dell", "hp", "msi", "white", "wingtech", "toshiba", "nec", "fujitsu", "lg", "samsung", "panasonic", "vaio", "gigabyte", "tongfang", "clevo", "huawei", "honor", "xiaomi", "medion", "dynabook", "getac", "advantech", "mouse", "acp", "lenovo")) {
                        $skipKeep = $false
                        if ($tok -eq "lenovo" -and $hostMfgUpper -match 'LENOVO') { $skipKeep = $true }
                        elseif ($tok -eq "dell" -and $hostMfgUpper -match 'DELL') { $skipKeep = $true }
                        elseif ($tok -eq "hp" -and $hostMfgUpper -match 'HP|HEWLETT') { $skipKeep = $true }
                        elseif ($tok -eq "asus" -and $hostMfgUpper -match 'ASUS') { $skipKeep = $true }
                        elseif ($tok -eq "acer" -and $hostMfgUpper -match 'ACER') { $skipKeep = $true }
                        elseif ($tok -eq "msi" -and $hostMfgUpper -match 'MSI|MICRO-STAR') { $skipKeep = $true }
                        elseif ($tok -eq "fujitsu" -and $hostMfgUpper -match 'FUJITSU') { $skipKeep = $true }
                        elseif ($tok -eq "toshiba" -and $hostMfgUpper -match 'TOSHIBA|DYNABOOK') { $skipKeep = $true }
                        elseif ($tok -eq "samsung" -and $hostMfgUpper -match 'SAMSUNG') { $skipKeep = $true }
                        elseif ($tok -eq "lg" -and $hostMfgUpper -match '\bLG\b') { $skipKeep = $true }
                        if (-not $skipKeep) { $foreignOemTokens.Add($tok) }
                    }
                    $foreignPat = '(?i)^hdx_?(?:' + (($foreignOemTokens.ToArray()) -join '|') + ')'
                    foreach ($d in $exportDirs) {
                        if ($d.Name -match '(?i)^hdx.*\.inf_' -and $d.Name -match $foreignPat) {
                            Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction SilentlyContinue
                            $prunedForeignCount++
                        }
                    }
                }

                # Ukloni Microsoft Print To PDF inbox drajver (prnms009.inf_*) jer je vec ugradjen u Windows i sadrzi .js constraint datoteke
                foreach ($d in $exportDirs) {
                    if ($d.Name -match '(?i)^prnms009\.inf_') {
                        Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction SilentlyContinue
                    }
                }

                # Za svaki duplirani .inf prefiks (pre _amd64_ / _x86_ / _arm64_), zadrzi samo najnoviji folder
                $remainingDirs = @(Get-ChildItem -Path $tempExportDir -Directory -ErrorAction SilentlyContinue)
                $groups = $remainingDirs | Group-Object { ($_.Name -replace '_(?:amd64|x86|arm64|wow64)_.*$', '').ToLowerInvariant() }
                $prunedDupCount = 0
                foreach ($grp in $groups) {
                    if ($grp.Count -gt 1) {
                        $sortedGrp = @($grp.Group | Sort-Object LastWriteTime -Descending)
                        for ($gi = 1; $gi -lt $sortedGrp.Count; $gi++) {
                            Remove-Item -LiteralPath $sortedGrp[$gi].FullName -Recurse -Force -ErrorAction SilentlyContinue
                            $prunedDupCount++
                        }
                    }
                }

                if (($prunedForeignCount -gt 0 -or $prunedDupCount -gt 0) -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
                    Write-ServisLog "DriverHarvest deduplikacija ($cleanModel): uklonjeno $prunedForeignCount tudjih OEM HDX varijanti i $prunedDupCount starijih duplikata drajvera pre pakovanja." -Level "INFO" -Component "DriverHarvest"
                }
            }
        } catch {}

        # Skeniranje izvezenih INF datoteka
        $allInfFiles = Get-ChildItem -Path $tempExportDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue
        if (-not $allInfFiles -or $allInfFiles.Count -eq 0) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Nisu pronadjeni izvezeni drajveri u privremenom direktorijumu za model $cleanModel." -Level "WARN" -Component "DriverHarvest"
            }
            return
        }

        # Odredjivanje skupa paketa prema rezimu berbe
        $targetInfFiles = @()
        $netInfFiles = @()

        foreach ($inf in $allInfFiles) {
            $isNet = $false
            try {
                $txt = Get-Content $inf.FullName -Raw -ErrorAction SilentlyContinue
                if ($txt -match '(?mi)^\s*Class\s*=\s*Net\b') {
                    $isNet = $true
                    $netInfFiles += $inf
                }
            } catch {}

            if ($effectiveHarvestMode -eq "NetOnly") {
                if ($isNet) { $targetInfFiles += $inf }
            } else {
                $targetInfFiles += $inf
            }
        }

        if ($targetInfFiles.Count -eq 0) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Nisu pronadjeni drajveri koji odgovaraju filteru ($effectiveHarvestMode) za model $cleanModel." -Level "DEBUG" -Component "DriverHarvest"
            }
            return
        }

        # 7. Single-Stream tar.exe lokalno pakovanje i atomski prenos (izbegava 22-minutno SMB kopiranje hiljada sitnih fajlova)
        $copiedFolders = 0
        $copiedNetFolders = 0
        $tarStoredOnSmb = $false
        try {
            if ($smbReady -and $netInfFiles -and $netInfFiles.Count -gt 0) {
                $nasNetDest = Join-Path $uncShare "Drivers\Harvested\Net\$cleanModel"
                if (-not (Test-Path $nasNetDest -ErrorAction SilentlyContinue)) {
                    New-Item -Path $nasNetDest -ItemType Directory -Force -ErrorAction Stop | Out-Null
                }
                $copiedNetDirs = @{}
                foreach ($netInf in $netInfFiles) {
                    $srcNetFolder = $netInf.DirectoryName
                    if (-not $copiedNetDirs.ContainsKey($srcNetFolder)) {
                        $copiedNetDirs[$srcNetFolder] = $true
                        $folderName = $netInf.Directory.Name
                        $destFolder = Join-Path $nasNetDest $folderName
                        if (-not (Test-Path $destFolder -ErrorAction SilentlyContinue)) {
                            New-Item -Path $destFolder -ItemType Directory -Force -ErrorAction Stop | Out-Null
                            Copy-Item -Path "$srcNetFolder\*" -Destination $destFolder -Recurse -Force -ErrorAction Stop
                        }
                        $copiedNetFolders++
                    }
                }
            }

            if ($effectiveHarvestMode -ne "NetOnly") {
                try {
                    $tarPath = Join-Path $env:TEMP ("$cleanModel.tar")
                    if (Test-Path $tarPath) { Remove-Item -Path $tarPath -Force -ErrorAction SilentlyContinue }
                    & tar.exe -cf "$tarPath" -C "$tempExportDir" . 2>$null
                    $tarExit = $LASTEXITCODE
                    if ($tarExit -eq 0 -and (Test-Path $tarPath) -and ((Get-Item $tarPath).Length -gt 0)) {
                        $newTarBytes = [long](Get-Item $tarPath).Length
                        if ($smbReady) {
                            try {
                                $nasArchivesDir = if ($nasArchivesDirBase) { $nasArchivesDirBase } else { Join-Path $uncShare "Drivers\Harvested\Archives" }
                                if (-not (Test-Path $nasArchivesDir -ErrorAction SilentlyContinue)) {
                                    New-Item -Path $nasArchivesDir -ItemType Directory -Force -ErrorAction Stop | Out-Null
                                }
                                $destTarPath = Join-Path $nasArchivesDir "$cleanModel.tar"
                                $existingHealthyTar = $false
                                if (Test-Path $destTarPath -ErrorAction SilentlyContinue) {
                                    $exInfo = Get-Item -LiteralPath $destTarPath -ErrorAction SilentlyContinue
                                    if ($exInfo -and $exInfo.Length -ge 1048576 -and $exInfo.Length -le $maxHealthyTarBytes) {
                                        $existingHealthyTar = $true
                                    }
                                }
                                if ($newTarBytes -gt $maxHealthyTarBytes -and $existingHealthyTar) {
                                    $newTarGb = [math]::Round($newTarBytes / 1GB, 2)
                                    $tarStoredOnSmb = $true
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "UPOZORENJE: Novo spakovana arhiva $cleanModel.tar ($newTarGb GB) premasuje bezbedan limit (5.0 GB). Zadrzavam postojeci brzi $cleanModel.tar na NAS-u." -Level "WARN" -Component "DriverHarvest"
                                    }
                                } else {
                                    $destTarTmp = Join-Path $nasArchivesDir "$cleanModel.tar.tmp.$PID"
                                    Copy-FileWithHeartbeat -SourcePath $tarPath -DestinationPath $destTarTmp -Label "$cleanModel.tar" -HarvestLockPath $harvestLockPath
                                    Move-Item -Path $destTarTmp -Destination $destTarPath -Force -ErrorAction Stop
                                    $destTarTmp = $null
                                    $tarStoredOnSmb = $true
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "Drajveri modela $cleanModel uspesno arhivirani u $cleanModel.tar na NAS-u (mrezni paketi: $copiedNetFolders)." -Level "SUCCESS" -Component "DriverHarvest"
                                    }
                                    if ($hubUrl) {
                                        $null = Send-ServisHubHarvestNotify -HubUrl $hubUrl -CleanModel $cleanModel -ArchiveFileName "$cleanModel.tar" -OsBuild $currHarvestBuild
                                    }
                                    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                                        Show-ServisDashboard -LiveStatus "[OK] Arhiva $cleanModel.tar sacuvana na NAS-u"
                                    }
                                }
                            } catch {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "UPOZORENJE: SMB snimanje tar arhive ($cleanModel.tar) nije uspelo: $($_.Exception.Message)" -Level "WARN" -Component "DriverHarvest"
                                }
                            }
                        }

                        if (-not $tarStoredOnSmb -and $hubUrl) {
                            if (Send-ModelDriverPackToServisHub -HubUrl $hubUrl -FilePath $tarPath -CleanModel $cleanModel -OsBuild $currHarvestBuild) {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "Drajveri modela $cleanModel uspesno uploadovani kao $cleanModel.tar na ServiceHub HTTP skladiste." -Level "SUCCESS" -Component "DriverHarvest"
                                }
                                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                                    Show-ServisDashboard -LiveStatus "[OK] Paket drajvera ($cleanModel.tar) sacuvan na ServiceHub"
                                }
                            } elseif (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "UPOZORENJE: HTTP upload arhive drajvera $cleanModel.tar na ServiceHub nije uspeo." -Level "WARN" -Component "DriverHarvest"
                            }
                        }
                    } else {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "UPOZORENJE: tar.exe pakovanje za $cleanModel nije proizvelo validnu arhivu (ExitCode=$tarExit)." -Level "WARN" -Component "DriverHarvest"
                        }
                    }
                } catch {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "UPOZORENJE: Arhiviranje drajvera u tar paket ($cleanModel.tar) nije uspelo: $($_.Exception.Message)" -Level "WARN" -Component "DriverHarvest"
                    }
                } finally {
                    if ($destTarTmp -and (Test-Path $destTarTmp -ErrorAction SilentlyContinue)) {
                        Remove-Item -Path $destTarTmp -Force -ErrorAction SilentlyContinue
                    }
                    if ($tarPath -and (Test-Path $tarPath)) {
                        Remove-Item -Path $tarPath -Force -ErrorAction SilentlyContinue
                    }
                }
            }

            # IMP-125b: Uklonjen tihi legacy Copy-Item -Recurse fallback u Models\<cleanModel> kada SMB/tar pukne
            if ($smbReady -and (-not $tarStoredOnSmb)) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "[IMP-125b] Export-ServisHardwareDrivers ($cleanModel): SMB/tar arhiviranje nije uspelo — preskacem legacy Copy-Item fallback u Models\ radi ustede prostora na NAS-u." -Level "WARN" -Component "DriverHarvest"
                }
            }
        } catch {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "UPOZORENJE: Arhiviranje drajvera na NAS server nije uspelo ($($_.Exception.Message)). Nastavljam sa servisnim procesom..." -Level "WARN" -Component "DriverHarvest"
            }
            if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                Show-ServisDashboard -LiveStatus "Upozorenje: Arhiviranje drajvera na NAS nije uspelo, nastavljam..."
            }
        }

    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "UPOZORENJE: Neocekivana greska tokom izvoza drajvera: $($_.Exception.Message)" -Level "WARN" -Component "DriverHarvest"
        }
    } finally {
        # Uklanjanje privremenog .tar.tmp.* fajla na NAS-u ako je ostao usled greske
        if ($destTarTmp -and (Test-Path -LiteralPath $destTarTmp -ErrorAction SilentlyContinue)) {
            Remove-Item -LiteralPath $destTarTmp -Force -ErrorAction SilentlyContinue
        }
        # Uklanjanje lock fajla na NAS-u ako je ovaj proces vlasnik
        if ($ownsHarvestLock -and $harvestLockPath -and (Test-Path -LiteralPath $harvestLockPath -ErrorAction SilentlyContinue)) {
            Remove-Item -LiteralPath $harvestLockPath -Force -ErrorAction SilentlyContinue
        }
        # Brisanje privremenog foldera i tar arhive u $env:TEMP
        if ($tempExportDir -and (Test-Path $tempExportDir)) {
            Remove-Item -Path $tempExportDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        if ($tarPath -and (Test-Path $tarPath)) {
            Remove-Item -Path $tarPath -Force -ErrorAction SilentlyContinue
        }
        # Garantovano raskidanje iskljucivo ove SMB sesije radi bezbednosti
        if ($smbMapped -and $uncShare) {
            Disconnect-ServisNasUpdatesShare -UncShare $uncShare
        }
    }
}

function Export-ServisNetworkDrivers {
    <#
    .SYNOPSIS
        Kompatibilni wrapper za Export-ServisHardwareDrivers.
    #>
    [CmdletBinding()]
    param(
        [switch]$Force
    )
    Export-ServisHardwareDrivers -Force:$Force
}

function Invoke-WindowsUpdateCycle {
    <#
    .SYNOPSIS
        Kompletan ciklus Windows Update procesa ukljucujuci NAS pre-patch, lokalne drajvere i COM API pretragu.
    #>
    param(
        [string]$LocalScriptPath = "C:\setup\Install-ServisApps.ps1"
    )
    Invoke-NasUpdatePrePatch
    Invoke-ModelDriversPreInstall
    Invoke-WindowsUpdatePhase -LocalScriptPath $LocalScriptPath
}

function Invoke-WindowsUpdatePhase {
    param(
        [string]$LocalScriptPath = "C:\setup\Install-ServisApps.ps1"
    )
    # 0a. Lokalni NAS pre-patch kumulativnih zakrpi ako je omogucen u konfiguraciji
    Invoke-NasUpdatePrePatch

    # 0b. Pre-instalacija kompletnih drajvera modela sa NAS-a pre COM API skeniranja
    Invoke-ModelDriversPreInstall

    # 0c. Primena mrežnih i hardverskih optimizacija za maksimalnu brzinu Windows Update-a
    Optimize-WUPerformance


    # Pokretanje bezbednog paralelnog radnika za instalaciju programa
    # Non-MSI programi (WinRAR, BatteryBar, Office Click-to-Run) se instaliraju odmah u pozadini.
    # MSI programi (.NET, Chrome, Acrobat) koriste Wait-MsiMutexAvailable kako bi sacekali oslobadjanje Windows Installera.
    if (-not $Global:AppWorkerProc -or $Global:AppWorkerProc.HasExited) {
        $Global:AppWorkerProc = Start-AppWorker -ScriptPath $LocalScriptPath
    }

    $cycle = if ($Global:State -and $Global:State.UpdateCycle) { $Global:State.UpdateCycle } else { 1 }
    $maxC = if ($Global:State -and $Global:State.MaxCycles) { $Global:State.MaxCycles } else { 3 }

    # Detaljna telemetrija nedostajucih PNP drajvera pre skeniranja
    $missingPnpPre = if (Get-Command Get-PnpMissingDriversDetail -ErrorAction SilentlyContinue) { Get-PnpMissingDriversDetail } else { @() }
    if ($missingPnpPre -and $missingPnpPre.Count -gt 0) {
        if (Get-Command Write-DiagnosticEvent -ErrorAction SilentlyContinue) {
            Write-DiagnosticEvent -Event "PNP_MISSING_PRE" -Data $missingPnpPre -Message "Pre pocetka WU (Krug $cycle) detektovano $($missingPnpPre.Count) uredjaja bez drajvera." -Component "Hardware"
        }
        foreach ($d in $missingPnpPre) {
            Write-ServisLog "  [PNP-NEDOSTAJE] $($d.FriendlyName) | Klasa: $($d.Class) | HWID: $($d.HardwareIDs)" -Level "WARN" -Component "Hardware"
        }
    } else {
        if (Get-Command Write-DiagnosticEvent -ErrorAction SilentlyContinue) {
            Write-DiagnosticEvent -Event "PNP_MISSING_PRE" -Data @() -Message "Svi hardverski drajveri su prepoznati." -Component "Hardware"
        }
    }

    if (Get-Command Wait-ServisUICooperativePause -ErrorAction SilentlyContinue) {
        Wait-ServisUICooperativePause -CheckpointName "Windows Update (Krug $cycle/$maxC)"
    }
    if (Get-Command Update-ServisUI -ErrorAction SilentlyContinue) {
        Update-ServisUI -Phase 2 -SubPhase "Windows Update (Krug $cycle/$maxC)" -StatusMessage "Pokrecem Windows Update skeniranje (Krug $cycle/$maxC)..." -ProgressPercent 25
    }

    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
        Show-ServisDashboard -LiveStatus "Pokrecem Windows Update skeniranje (Krug $cycle/$maxC)..."
    }

    # Ako je u medjuvremenu prekinut net, sacekaj kabl
    while (-not (Test-Internet)) {
        if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
            Show-ServisDashboard -LiveStatus "[PAZNJA] NEMA INTERNETA! Prikljucite mrezni kabl za Windows Update..." -SubLogs @(
                "Cekam mreznu konekciju radi preuzimanja zakrpa i drajvera..."
            )
        }
        Start-Sleep -Seconds 5
    }

    # 1. Registracija Microsoft Update servisa (obuhvata drajvere proizvodjaca hardvera)
    $muServiceId = "7971f918-a847-4430-9279-4a52d1efe18d"
    $isMuRegistered = $false
    try {
        $ServiceManager = New-Object -ComObject Microsoft.Update.ServiceManager
        $ServiceManager.ClientApplicationID = "WIS Servis Toolkit"
        foreach ($svc in $ServiceManager.Services) {
            if ($svc.ServiceID -eq $muServiceId) { $isMuRegistered = $true; break }
        }
        if (-not $isMuRegistered) {
            $ServiceManager.AddService2($muServiceId, 7, "") | Out-Null
            $isMuRegistered = $true
        }
    } catch { $isMuRegistered = $false }

    try {
        $maxAttempts = 3
        $SearchResult = $null
        $UpdateCount = 0

        for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
            $missingHW = 0
            if (Get-Command Get-MissingHardwareCount -ErrorAction SilentlyContinue) {
                $missingHW = Get-MissingHardwareCount
            }
            $statusText = "Pretrazujem Microsoft servere za zakrpe i drajvere (Pokusaj $attempt/$maxAttempts)"
            if ($missingHW -gt 0) { $statusText += " [Otkriveno $missingHW uredjaja bez drajvera]" }
            if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                Show-ServisDashboard -LiveStatus "$statusText..."
            }

            if ($attempt -gt 1 -or $cycle -eq 1) {
                try {
                    Start-Process "usoclient.exe" -ArgumentList "StartInteractiveScan" -WindowStyle Hidden -ErrorAction SilentlyContinue
                } catch {}
                Start-Sleep -Seconds 3
            }

            try {
                $UpdateSession = New-Object -ComObject Microsoft.Update.Session
                $UpdateSearcher = $UpdateSession.CreateUpdateSearcher()

                if ($isMuRegistered) {
                    $UpdateSearcher.ServerSelection = 3
                    $UpdateSearcher.ServiceID = $muServiceId
                } else {
                    $UpdateSearcher.ServerSelection = 2
                }

                $SearchResult = $UpdateSearcher.Search("IsInstalled=0 and IsHidden=0")
                $UpdateCount = if ($SearchResult -and $SearchResult.Updates) { $SearchResult.Updates.Count } else { 0 }
            } catch {
                $UpdateCount = 0
                try {
                    $UpdateSearcher.ServerSelection = 2
                    $SearchResult = $UpdateSearcher.Search("IsInstalled=0 and IsHidden=0")
                    $UpdateCount = if ($SearchResult -and $SearchResult.Updates) { $SearchResult.Updates.Count } else { 0 }
                } catch {
                    try {
                        $UpdateSearcher.ServerSelection = 0
                        $SearchResult = $UpdateSearcher.Search("IsInstalled=0")
                        $UpdateCount = if ($SearchResult -and $SearchResult.Updates) { $SearchResult.Updates.Count } else { 0 }
                    } catch { $UpdateCount = 0 }
                }
            }

            if ($UpdateCount -gt 0) {
                break
            }

            if ($attempt -lt $maxAttempts) {
                $waitMsg = if ($missingHW -gt 0) { "Hardver ceka $missingHW drajvera sa servera" } else { "Inicijalizacija baze zakrpa novog sistema" }
                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                    Show-ServisDashboard -LiveStatus "Katalog se sinhronizuje ($waitMsg). Cekam server..." -SubLogs @(
                        "Windows Update Agent uspostavlja kontakt sa Microsoft katalogom...",
                        "Sledeci pokusaj pretrage za 12 sekundi (Pokusaj $($attempt + 1) od $maxAttempts)..."
                    )
                }
                try { Restart-Service -Name wuauserv -Force -ErrorAction SilentlyContinue } catch {}
                Start-Sleep -Seconds 12
            }
        }

        if ($UpdateCount -eq 0) {
            $finalMissingHW = 0
            if (Get-Command Get-MissingHardwareCount -ErrorAction SilentlyContinue) {
                $finalMissingHW = Get-MissingHardwareCount
            }
            if ($finalMissingHW -gt 0 -and $cycle -eq 1) {
                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                    Show-ServisDashboard -LiveStatus "[PAZNJA] Server trenutno nije vratio drajvere ($finalMissingHW uredjaja neprepoznato)!" -SubLogs @(
                        "Moguci uzrok: Serveru je potrebno par minuta da profilise cipset ili je privremeno preopterecen.",
                        "Pritisnite [P] za ponovnu pretragu ili [ENTER] za prelazak na programe...",
                        "(Automatski prelazak na instalaciju programa za 15 sekundi)"
                    )
                }
                $userChoice = ""
                $isWorker = ($Global:Worker -or $Global:WIS_UI_Backend -eq "Pipeline")
                if (-not $isWorker) {
                    $sw = [System.Diagnostics.Stopwatch]::StartNew()
                    while ($sw.Elapsed.TotalSeconds -lt 15) {
                        try {
                            if ([Console]::KeyAvailable) {
                                $k = [Console]::ReadKey($true)
                                $userChoice = $k.KeyChar.ToString().ToUpper()
                                break
                            }
                        } catch {
                            # Preusmeren STDIN baca InvalidOperationException - ignorisi i nastavi
                            break
                        }
                        Start-Sleep -Milliseconds 250
                    }
                }
                if ($userChoice -eq "P") {
                    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                        Show-ServisDashboard -LiveStatus "Ponovo pokrecem Windows Update proceduru na zahtev servisera..."
                    }
                    Start-Sleep -Seconds 2
                    return
                }
            }

            if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                Show-ServisDashboard -LiveStatus "[OK] SISTEM JE AZURIRAN! Nema novih zakrpa ni drajvera." -SubLogs @("Svi drajveri i bezbednosne zakrpe su uspesno instalirani.")
            }
            # Automatska berba i arhiviranje hardverskih drajvera na centralni NAS
            Export-ServisHardwareDrivers
            Start-Sleep -Seconds 3
            if ($Global:State) {
                $Global:State.Phase = 3
                if (Get-Command Save-State -ErrorAction SilentlyContinue) { Save-State }
            }
        } else {
            # Filtriranje paketa prema servisnoj konfiguraciji (DriversOnly, SkipCumulative, Full)
            $wuMode = Get-WUConfigMode
            $rawTotal = $SearchResult.Updates.Count
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Katalog vratio $rawTotal stavki. Primenjujem servisni filter: $wuMode..." -Level "INFO" -Component "Phase2"
            }

            $PendingUpdates = [System.Collections.Generic.List[object]]::new()
            for ($k = 0; $k -lt $rawTotal; $k++) {
                $item = $SearchResult.Updates.Item($k)
                # IMP-134 (Opcija A): Stroga blokada WUA Firmware/BIOS/UEFI/TPM/ME stavki
                if (Test-WisWuaFirmwareUpdate -UpdateItem $item) {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "[FIRMWARE_BLOCK] [IMP-134] Invoke-WindowsUpdatePhase: Blokirana WUA Firmware stavka: $($item.Title)" -Level "WARN" -Component "Phase2"
                    }
                    continue
                }
                $isDrv = Test-IsDriverUpdate -UpdateItem $item
                $isCum = Test-IsCumulativeUpdate -UpdateItem $item

                $include = $false
                if ($wuMode -eq "DriversOnly") {
                    if ($isDrv -and (-not $isCum)) { $include = $true }
                } elseif ($wuMode -eq "SkipCumulative") {
                    if (-not $isCum) { $include = $true }
                } else {
                    $include = $true
                }

                if ($include) {
                    if (-not $item.EulaAccepted) {
                        try { $item.AcceptEula() } catch {}
                    }
                    $PendingUpdates.Add($item)
                } else {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "Preskacem stavku (Rezim: $wuMode - integrisano u ISO): $($item.Title)" -Level "DEBUG" -Component "Phase2"
                    }
                }
            }

            $UpdateCount = $PendingUpdates.Count

            if ($UpdateCount -eq 0) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Nakon primene filtera ($wuMode) nema preostalih drajvera za instalaciju. Sistem je hardverski kompletiran." -Level "SUCCESS" -Component "Phase2"
                }
                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                    Show-ServisDashboard -LiveStatus "[OK] HARDVERSKI DRAJVERI KOMPLETIRANI! Prelazim na sledecu fazu..." -SubLogs @(
                        "Svi pronadjeni hardverski drajveri su vec ugradjeni.",
                        "Kumulativne nadogradnje su integrisane u instalacioni ISO."
                    )
                }
                # Automatska berba i arhiviranje hardverskih drajvera na centralni NAS
                Export-ServisHardwareDrivers
                Start-Sleep -Seconds 3
                if ($Global:State) {
                    $Global:State.Phase = 3
                    if (Get-Command Save-State -ErrorAction SilentlyContinue) { Save-State }
                }
                return
            }

            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Zapocinjem sekvencijalnu instalaciju $UpdateCount drajvera (jedan po jedan sa zivim TUI progresom)..." -Level "STEP" -Component "Phase2"
            }

            # ------------------------------------------------------------------
            # SEKVENCIJALNI RAD: Drajver po drajver (Preuzmi -> Instaliraj -> TUI)
            # ------------------------------------------------------------------
            $InstalledCount = 0
            $requiresReboot = $false

            for ($i = 0; $i -lt $UpdateCount; $i++) {
                $u = $PendingUpdates[$i]
                $curr = $i + 1

                # 1. POJEDINACNO PREUZIMANJE (Brzo, 2-5s po paketu)
                if (-not $u.IsDownloaded) {
                    $dlTxt = Format-WUProgress -Done $i -Total $UpdateCount
                    $inTxt = Format-WUProgress -Done $InstalledCount -Total $UpdateCount
                    $queueDisplay = Get-WUQueueDisplay -Queue $PendingUpdates

                    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                        Show-ServisDashboard `
                            -LiveStatus "Preuzimam drajver $curr od ${UpdateCount}: $($u.Title)" `
                            -DownloadProgress $dlTxt `
                            -InstallProgress $inTxt `
                            -SubLogs $queueDisplay
                    }
                    if (Get-Command Send-ServisHeartbeat -ErrorAction SilentlyContinue) {
                        $pctProg = [math]::Round(($i / $UpdateCount) * 100)
                        Send-ServisHeartbeat -LiveStatus "Preuzimam drajver ($curr/$UpdateCount): $($u.Title)" -WorkerProgress $pctProg
                    }
                    if (Get-Command Update-ServisUI -ErrorAction SilentlyContinue) {
                        $pctProg = [math]::Round(($i / $UpdateCount) * 100)
                        Update-ServisUI -Phase 2 -SubPhase "WU Preuzimanje ($curr/$UpdateCount)" -StatusMessage "Preuzimam: $($u.Title)" -ProgressPercent $pctProg
                    }

                    $singleDl = New-Object -ComObject Microsoft.Update.UpdateColl
                    $singleDl.Add($u) | Out-Null
                    $Downloader = $UpdateSession.CreateUpdateDownloader()
                    $Downloader.Updates = $singleDl
                    $swDl = [System.Diagnostics.Stopwatch]::StartNew()
                    try {
                        $Downloader.Download() | Out-Null
                        $swDl.Stop()
                        $durDl = [math]::Round($swDl.Elapsed.TotalSeconds, 1)
                        if (Get-Command Add-WisBenchmarkTransfer -ErrorAction SilentlyContinue) {
                            $uBytes = [long]0
                            try { if ($u.MaxDownloadSize) { $uBytes = [long]$u.MaxDownloadSize } } catch {}
                            $uCat = if (Test-IsDriverUpdate -UpdateItem $u) { "driver" } else { "update" }
                            Add-WisBenchmarkTransfer -Source "wan_miss" -Category $uCat -Bytes $uBytes -DurationMs $swDl.Elapsed.TotalMilliseconds -ItemName $u.Title | Out-Null
                        }
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Preuzet drajver ($curr/$UpdateCount): $($u.Title) za ${durDl}s" -Level "SUCCESS" -Component "Phase2"
                        }
                    } catch {
                        $swDl.Stop()
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Greska pri preuzimanju drajvera $($u.Title): $($_.Exception.Message)" -Level "WARN" -Component "Phase2"
                        }
                    }
                }

                # 2. POJEDINACNA INSTALACIJA (Brzo, 3-10s po paketu)
                if ($u.IsDownloaded) {
                    $dlTxt = Format-WUProgress -Done $curr -Total $UpdateCount
                    $inTxt = Format-WUProgress -Done $InstalledCount -Total $UpdateCount
                    $queueDisplay = Get-WUQueueDisplay -Queue $PendingUpdates

                    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                        Show-ServisDashboard `
                            -LiveStatus "Instaliram drajver $curr od ${UpdateCount}: $($u.Title)" `
                            -DownloadProgress $dlTxt `
                            -InstallProgress $inTxt `
                            -SubLogs $queueDisplay
                    }
                    if (Get-Command Send-ServisHeartbeat -ErrorAction SilentlyContinue) {
                        $pctProg = [math]::Round(($curr / $UpdateCount) * 100)
                        Send-ServisHeartbeat -LiveStatus "Instaliram drajver ($curr/$UpdateCount): $($u.Title)" -WorkerProgress $pctProg
                    }
                    if (Get-Command Update-ServisUI -ErrorAction SilentlyContinue) {
                        $pctProg = [math]::Round(($curr / $UpdateCount) * 100)
                        Update-ServisUI -Phase 2 -SubPhase "WU Instalacija ($curr/$UpdateCount)" -StatusMessage "Instaliram: $($u.Title)" -ProgressPercent $pctProg
                    }

                    $singleInst = New-Object -ComObject Microsoft.Update.UpdateColl
                    $singleInst.Add($u) | Out-Null
                    $Installer = $UpdateSession.CreateUpdateInstaller()
                    $Installer.Updates = $singleInst

                    # Postavi OS-wide flag da je WU instalacija aktivna (jedinstvena putanja HKLM:\SOFTWARE\WIS)
                    if (-not (Test-Path "HKLM:\SOFTWARE\WIS")) {
                        New-Item -Path "HKLM:\SOFTWARE\WIS" -Force -ErrorAction SilentlyContinue | Out-Null
                    }
                    Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuActive" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
                    try {
                        $swWu = [System.Diagnostics.Stopwatch]::StartNew()
                        $instRes = $Installer.Install()
                        $swWu.Stop()
                        $durWu = [math]::Round($swWu.Elapsed.TotalSeconds, 1)
                        $resCode = if ($instRes) { $instRes.ResultCode } else { "Unknown" }
                        $resText = switch ($resCode) {
                            2 { "Uspesno" }
                            3 { "Uspesno sa greskama" }
                            4 { "Neuspesno" }
                            5 { "Prekinuto" }
                            default { "Kod: $resCode" }
                        }
                        $logLevel = if ($resCode -eq 2) { "SUCCESS" } else { "WARN" }
                        $diagExitCode = $resCode
                        if ($resCode -eq 4 -and $instRes) {
                            $subRes = try { $instRes.GetUpdateResult(0) } catch { $null }
                            if ($subRes) {
                                $hresInt = $subRes.HResult
                                $hexHres = "0x{0:x8}" -f ($hresInt -band 0xFFFFFFFF)
                                if ($hexHres -eq "0x8024200b" -or $hexHres -eq "0x80070103") {
                                    $resText = "Noviji drajver vec prisutan na sistemu ($hexHres)"
                                    $logLevel = "INFO"
                                    $diagExitCode = 0
                                }
                            }
                        }
                        if ($instRes.RebootRequired) { $requiresReboot = $true }
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Instaliran drajver ($curr/$UpdateCount): $($u.Title) -> $resText za ${durWu}s (RebootRequired: $($instRes.RebootRequired))" -Level $logLevel -Component "Phase2"
                        }
                        if (Get-Command Write-DiagnosticEvent -ErrorAction SilentlyContinue) {
                            Write-DiagnosticEvent -Event "WU_PACKAGE_RESULT" -App $u.Title -ExitCode $diagExitCode -DurationSec $durWu -Status $resText -Level $logLevel -Component "Phase2"
                        }
                        $InstalledCount++
                    } catch {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Greska pri instalaciji drajvera $($u.Title): $($_.Exception.Message)" -Level "ERROR" -Component "Phase2"
                        }
                        if (Get-Command Write-DiagnosticEvent -ErrorAction SilentlyContinue) {
                            Write-DiagnosticEvent -Event "WU_PACKAGE_ERROR" -App $u.Title -ExitCode -1 -Status "ERROR" -Message $_.Exception.Message -Level "ERROR" -Component "Phase2"
                        }
                        $InstalledCount++
                    } finally {
                        Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuActive" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
                    }
                }
            }

            $dlTxt = Format-WUProgress -Done $UpdateCount -Total $UpdateCount
            $inTxt = Format-WUProgress -Done $InstalledCount -Total $UpdateCount
            $finalQueue = Get-WUQueueDisplay -Queue $PendingUpdates
            if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                Show-ServisDashboard `
                    -LiveStatus "Krug $cycle obradjen! Zavrseno $InstalledCount od $UpdateCount azuriranja." `
                    -DownloadProgress $dlTxt `
                    -InstallProgress $inTxt `
                    -SubLogs $finalQueue
            }
            Start-Sleep -Seconds 2

            # Dvosmerna berba i arhiviranje preuzetih/instaliranih Windows zakrpi na centralni NAS / ServiceHub
            try {
                Export-ServisWindowsUpdates -Updates $PendingUpdates
            } catch {}

            if (Test-Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired") {
                $requiresReboot = $true
            }

            # Cekanje paralelnog radnika ako je jos u toku pre restarta
            if ($Global:AppWorkerProc -and (-not $Global:AppWorkerProc.HasExited)) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Windows Update krug je zavrsen, ali pozadinska instalacija programa jos traje. Cekam radnika pre restarta..." -Level "INFO" -Component "Parallel"
                }
                $waitSec = 0
                while ((-not $Global:AppWorkerProc.HasExited) -and ($waitSec -lt 900)) {
                    $wStatus = if (Get-Command Get-AppWorkerStatus -ErrorAction SilentlyContinue) { Get-AppWorkerStatus } else { $null }
                    $appInfo = if ($wStatus) { "$($wStatus.CurrentApp) ($($wStatus.Progress)%)" } else { "Instalacija programa u toku..." }
                    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                        Show-ServisDashboard `
                            -LiveStatus "Windows Update krug zavrsen. Cekam zavrsetak instalacije programa pre restarta..." `
                            -SubLogs @(
                                "Programi se instaliraju u pozadini: $appInfo",
                                "Sistem ce se automatski restartovati za sledeci krug Windows Update-a cim programi zavrse."
                            )
                    }
                    Start-Sleep -Seconds 3
                    $waitSec += 3
                }
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Paralelna instalacija programa je zavrsena. Nastavljam sa restartom." -Level "SUCCESS" -Component "Parallel"
                }
            }

            # Detaljna telemetrija preostalih nedostajucih drajvera na kraju ovog kruga
            $missingPnpPost = if (Get-Command Get-PnpMissingDriversDetail -ErrorAction SilentlyContinue) { Get-PnpMissingDriversDetail } else { @() }
            if (Get-Command Write-DiagnosticEvent -ErrorAction SilentlyContinue) {
                Write-DiagnosticEvent -Event "PNP_MISSING_POST" -Data $missingPnpPost -Message "Na kraju WU kruga $cycle preostalo $($missingPnpPost.Count) uredjaja bez drajvera." -Component "Hardware"
            }

            # Provera broja krugova i restart
            if ($cycle -lt $maxC) {
                if ($Global:State) {
                    $Global:State.UpdateCycle = $cycle + 1
                    if (Get-Command Save-State -ErrorAction SilentlyContinue) { Save-State }
                }

                Set-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" -Name "AutoAdminLogon" -Value "1" -ErrorAction SilentlyContinue
                $resumeUser = "Korisnik"
                try {
                    if (-not (Get-LocalUser -Name "Korisnik" -ErrorAction SilentlyContinue)) {
                        $activeBrandUser = Get-LocalUser -ErrorAction SilentlyContinue | Where-Object {
                            $_.Enabled -and $_.Name -notin @("Administrator", "Guest", "DefaultAccount", "WDAGUtilityAccount")
                        } | Select-Object -ExpandProperty Name -First 1
                        if ($activeBrandUser) { $resumeUser = $activeBrandUser }
                    }
                } catch {}
                Set-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon" -Name "DefaultUserName" -Value $resumeUser -ErrorAction SilentlyContinue

                $runCmd = "powershell.exe -NoProfile -NoExit -ExecutionPolicy Bypass -File `"$LocalScriptPath`""
                Set-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce" -Name "ServisDeployResume" -Value $runCmd -Force

                for ($sec = 5; $sec -gt 0; $sec--) {
                    if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                        Show-ServisDashboard -LiveStatus "Krug $cycle instaliran! RESTARTUJEM RACUNAR ZA $sec SEKUNDI..." -SubLogs @(
                            "Skripta automatski nastavlja sledeci krug provere azuriranja i drajvera."
                        )
                    }
                    Start-Sleep -Seconds 1
                }
                Restart-Computer -Force
                exit
            } else {
                if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
                    Show-ServisDashboard -LiveStatus "Dostignut maksimalan broj restarta ($maxC). Nastavljam na optimizaciju i programe..."
                }
                # Automatska berba i arhiviranje hardverskih drajvera na centralni NAS
                Export-ServisHardwareDrivers
                Start-Sleep -Seconds 3
                if ($Global:State) {
                    $Global:State.Phase = 3
                    if (Get-Command Save-State -ErrorAction SilentlyContinue) { Save-State }
                }
            }
        }
    } catch {
        if (Get-Command Show-ServisDashboard -ErrorAction SilentlyContinue) {
            Show-ServisDashboard -LiveStatus "UPOZORENJE pri radu Windows Update-a: $($_.Exception.Message). Nastavljam dalje..."
        }
        Start-Sleep -Seconds 4
        if ($Global:State) {
            $Global:State.Phase = 3
            if (Get-Command Save-State -ErrorAction SilentlyContinue) { Save-State }
        }
    } finally {
        Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuActive" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
    }
}

function Restore-ServisNetworkConnectivityIfNeeded {
    <#
    .SYNOPSIS
        Detektuje gubitak konekcije ka ServisHub-u / NAS-u nakon instalacije drajvera u Fazi 2
        i pokusava automatski oporavak (Restart-NetAdapter / pnputil /restart-device).
    #>
    [CmdletBinding()]
    param(
        [int]$WaitSeconds = 12
    )

    try {
        $hubUrl = Get-WisUpdateHubEndpoint
        $hubHost = "192.168.170.254"
        if ($hubUrl -and $hubUrl -match 'https?://([^/:]+)') {
            $hubHost = $matches[1]
        }

        $pingOk = $false
        try {
            $pingOk = Test-Connection -ComputerName $hubHost -Count 1 -Quiet -ErrorAction SilentlyContinue
        } catch {}
        if ($pingOk) { return $true }

        Start-Sleep -Seconds 3
        try {
            if (Test-Connection -ComputerName $hubHost -Count 1 -Quiet -ErrorAction SilentlyContinue) {
                return $true
            }
        } catch {}

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Restore-ServisNetworkConnectivityIfNeeded: Mrezna veza ka $hubHost prekinuta nakon instalacije drajvera. Pokrecem automatski oporavak adaptera..." -Level "WARN" -Component "NetworkRecovery"
        }

        if (Get-Command Get-NetAdapter -ErrorAction SilentlyContinue) {
            $physAdapters = @(Get-NetAdapter -Physical -ErrorAction SilentlyContinue | Where-Object {
                $_.InterfaceDescription -notmatch '(?i)virtual|hyper-v|vmware|loopback|tap|vpn|bluetooth'
            })
            foreach ($ad in $physAdapters) {
                try {
                    Disable-NetAdapter -Name $ad.Name -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
                    Start-Sleep -Milliseconds 500
                    Enable-NetAdapter -Name $ad.Name -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
                } catch {
                    try {
                        Restart-NetAdapter -Name $ad.Name -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
                    } catch {}
                }
            }
        } elseif (Get-Command Get-PnpDevice -ErrorAction SilentlyContinue) {
            $netDevs = @(Get-PnpDevice -Class Net -PresentOnly -ErrorAction SilentlyContinue | Where-Object {
                $_.InstanceId -notmatch '^(ROOT|SWD)\\'
            })
            foreach ($nd in $netDevs) {
                try { & pnputil.exe /restart-device "$($nd.InstanceId)" >$null 2>&1 } catch {}
            }
        }

        $deadline = [DateTime]::UtcNow.AddSeconds([Math]::Max(3, $WaitSeconds))
        while ([DateTime]::UtcNow -lt $deadline) {
            try {
                if (Test-Connection -ComputerName $hubHost -Count 1 -Quiet -ErrorAction SilentlyContinue) {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "Restore-ServisNetworkConnectivityIfNeeded: Mrezna veza ka $hubHost uspesno oporavljena!" -Level "SUCCESS" -Component "NetworkRecovery"
                    }
                    return $true
                }
            } catch {}
            Start-Sleep -Seconds 2
        }
        return $false
    } catch {
        return $false
    }
}

function Invoke-Phase2Drivers {
    [CmdletBinding()]
    param(
        [string]$LocalSetupDir = "C:\setup",
        [switch]$SkipWindowsUpdate,
        [ValidateSet("FastNas", "InstallStaged", "ApplyDeferredRename", "PostRebootFinalize", "DeltaHarvest", "Full")]
        [string]$Stage = "FastNas"
    )

    $null = Confirm-WisQuarantinedInfs -LocalSetupDir $LocalSetupDir

    if ($Stage -eq "InstallStaged") {
        Invoke-StagedDriverInstall -LocalSetupDir $LocalSetupDir
        return
    }
    if ($Stage -eq "ApplyDeferredRename") {
        $null = Invoke-PendingBrandAccountRenameFromStage -LocalSetupDir $LocalSetupDir
        return
    }
    if ($Stage -eq "PostRebootFinalize") {
        Invoke-PostRebootDriverFinalize -LocalSetupDir $LocalSetupDir
        return
    }
    if ($Stage -eq "DeltaHarvest") {
        $null = Invoke-DeltaDriverHarvest -LocalSetupDir $LocalSetupDir
        return
    }

    $Global:CurrentPhase = 2
    if (-not $Global:State) { $Global:State = @{} }
    $Global:State.Phase = 2

    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "=== POKRETANJE FAZE 2: Drajveri i PnP Integracija ===" -Level "STEP" -Component "Phase2"
    }
    if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
        Send-IpcProgress -Progress 5 -Phase 2 -PhaseName "Drajveri" -SubPhase "Inicijalizacija" -StatusMessage "Skeniranje hardverskih komponenti i drajvera..."
    }

    if (Get-Command Wait-ServisUICooperativePause -ErrorAction SilentlyContinue) {
        Wait-ServisUICooperativePause -CheckpointName "Faza 2 - Pocetak"
    }

    # Uvoz StepGuard modula ukoliko funkcija Invoke-WisStep nije registrovana u sesiji
    if (-not (Get-Command Invoke-WisStep -ErrorAction SilentlyContinue)) {
        $stepGuardMod = @(
            (Join-Path $PSScriptRoot "WIS.StepGuard.psm1"),
            (Join-Path $PSScriptRoot "..\Modules\WIS.StepGuard.psm1"),
            (Join-Path $LocalSetupDir "Skripte\Modules\WIS.StepGuard.psm1"),
            "C:\setup\Skripte\Modules\WIS.StepGuard.psm1"
        ) | Where-Object { Test-Path $_ } | Select-Object -First 1
        if ($stepGuardMod) { Import-Module $stepGuardMod -Force -ErrorAction SilentlyContinue }
    }

    # Uvoz Hardware modula ukoliko funkcija Test-WisDeviceManagerClean nije registrovana
    if (-not (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue)) {
        $hwMod = @(
            (Join-Path $PSScriptRoot "WIS.Hardware.psm1"),
            (Join-Path $PSScriptRoot "..\Modules\WIS.Hardware.psm1"),
            (Join-Path $LocalSetupDir "Skripte\Modules\WIS.Hardware.psm1"),
            "C:\setup\Skripte\Modules\WIS.Hardware.psm1"
        ) | Where-Object { Test-Path $_ } | Select-Object -First 1
        if ($hwMod) { Import-Module $hwMod -Force -ErrorAction SilentlyContinue }
    }

    # Emitovanje liste svih koraka u stanju WAIT da bi UI odmah iscrtao listu koraka
    $phase2StepCatalog = @(
        @{ Id = "P2.Identify";  Title = "Identifikacija računara i hardvera" },
        @{ Id = "P2.NasCache";  Title = "TrueNAS model drajveri i pre-patch zakrpe" },
        @{ Id = "P2.Vmd";       Title = "Intel VMD / RST skladišni drajveri" },
        @{ Id = "P2.Pnp";       Title = "PnP instalacija lokalnih drajvera" },
        @{ Id = "P2.Diag";      Title = "Dijagnostika preostalih uređaja" },
        @{ Id = "P2.WuDrivers"; Title = "Hardverski drajveri preko Windows Update-a" }
    )
    foreach ($sc in $phase2StepCatalog) {
        if (Get-Command Send-IpcStep -ErrorAction SilentlyContinue) {
            Send-IpcStep -Phase 2 -StepId $sc.Id -Title $sc.Title -State "WAIT" -Reason ""
        }
    }

    $phaseCtx = @{
        ModelName = "Standardni PC"
        SerialNum = "N/A"
        SkipWU    = [bool]$SkipWindowsUpdate
    }

    # =========================================================================
    # 1. IDENTIFIKACIJA MODELA I HARDVERSKIH PARAMETARA - P2.Identify (-NoSkip)
    # =========================================================================
    $null = Invoke-WisStep -Phase 2 -StepId "P2.Identify" -Title "Identifikacija računara i hardvera" -NoSkip -Test {
        return @{ Done = $true; Reason = "Identifikacija računara obavezna" }
    } -Action {
        try {
            $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
            $bios = Get-CimInstance Win32_Bios -ErrorAction SilentlyContinue
            if ($cs -and $cs.Model) { $phaseCtx.ModelName = ($cs.Model -replace '\s+', ' ').Trim() }
            if ($bios -and $bios.SerialNumber) { $phaseCtx.SerialNum = $bios.SerialNumber.Trim() }
        } catch {}

        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Detektovan racunar: $($phaseCtx.ModelName) (Serijski broj: $($phaseCtx.SerialNum))" -Level "INFO" -Component "Hardware"
        }
        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
            Send-IpcProgress -Progress 15 -Phase 2 -PhaseName "Drajveri" -SubPhase "Identifikacija" -StatusMessage "Identifikovan model: $($phaseCtx.ModelName)"
        }

        try { Optimize-WUPerformance } catch {}
        try {
            if (Get-Command Send-WisModelDnaToHub -ErrorAction SilentlyContinue) {
                Send-WisModelDnaToHub | Out-Null
            }
        } catch {}
        # IMP-98: Rani, vidljivo logovan P2 OEM prefetch za podrzane modele (uklj. Surface Laptop 6/7)
        try {
            $null = Invoke-WisEarlyOemPrefetch
        } catch {}
    }

    # =========================================================================
    # 2. TRUENAS MODEL DRAJVERI I PRE-PATCH - P2.NasCache
    # =========================================================================
    $null = Invoke-WisStep -Phase 2 -StepId "P2.NasCache" -Title "TrueNAS model drajveri i pre-patch zakrpe" -JournalTtlHours 6 -Test {
        if (Test-Path "C:\setup\nas-prepatch-done.flag") {
            return @{ Done = $true; Reason = "TrueNAS model drajveri i pre-patch zakrpe su obradjeni" }
        }
        return @{ Done = $false; Reason = "NAS pre-patch i provera zakrpa jos nisu izvrseni na ovom sistemu" }
    } -Action {
        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
            Send-IpcProgress -Progress 20 -Phase 2 -PhaseName "Drajveri" -SubPhase "TrueNAS Keš" -StatusMessage "Provera single-stream drajvera (<Model>.tar) i zakrpa na TrueNAS-u..."
        }
        try {
            Invoke-NasUpdatePrePatch
        } catch {}
        try {
            $setupFlagDir = "C:\setup"
            if (-not (Test-Path $setupFlagDir)) {
                New-Item -Path $setupFlagDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
            }
            Set-Content -Path "C:\setup\nas-prepatch-done.flag" -Value (Get-Date).ToString("o") -Encoding UTF8 -Force -ErrorAction SilentlyContinue
        } catch {}
    }

    # Pronalazenje lokalnih i staged paketa drajvera
    $driverFolders = @(
        (Join-Path $LocalSetupDir "Drivers"),
        (Join-Path $LocalSetupDir "Programi\Drivers"),
        "C:\setup\Drivers",
        "C:\setup\Programi\Drivers"
    )
    foreach ($d in (Get-PSDrive -PSProvider FileSystem -ErrorAction SilentlyContinue)) {
        $cand1 = Join-Path "$($d.Root)" "Drivers"
        $cand2 = Join-Path "$($d.Root)" "sources\`$OEM`$\`$1\setup\Drivers"
        if ($driverFolders -notcontains $cand1) { $driverFolders += $cand1 }
        if ($driverFolders -notcontains $cand2) { $driverFolders += $cand2 }
    }

    # =========================================================================
    # 3. INTEL VMD / RST STORAGE DRAJVERI - P2.Vmd
    # =========================================================================
    $null = Invoke-WisStep -Phase 2 -StepId "P2.Vmd" -Title "Intel VMD / RST skladišni drajveri" -Test {
        try {
            $storageDevs = Get-CimInstance Win32_PnPEntity -Filter "PNPClass = 'SCSIAdapter' or PNPClass = 'HDC'" -ErrorAction SilentlyContinue
            $hasVmd = $false
            $vmdOk = $false
            foreach ($sd in $storageDevs) {
                if ($sd.Name -match '(?i)vmd|rst|optane|raid' -or $sd.DeviceID -match 'VEN_8086&(DEV_9A0B|DEV_A77F|DEV_7D0B)') {
                    $hasVmd = $true
                    if ($sd.ConfigManagerErrorCode -eq 0) {
                        $vmdOk = $true
                    }
                }
            }
            if (-not $hasVmd) {
                return @{ Done = $true; Reason = "Nema Intel VMD/RST kontrolera na sistemu (standardni NVMe/AHCI)" }
            } elseif ($vmdOk) {
                return @{ Done = $true; Reason = "Intel VMD/RST kontroler radi ispravno (ConfigManagerErrorCode = 0)" }
            } else {
                return @{ Done = $false; Reason = "Intel VMD kontroler zahteva instalaciju drajvera" }
            }
        } catch {
            return @{ Done = $false; Reason = "Greška pri proveri VMD kontrolera: $($_.Exception.Message)" }
        }
    } -Action {
        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
            Send-IpcProgress -Progress 25 -Phase 2 -PhaseName "Drajveri" -SubPhase "Intel VMD / RST" -StatusMessage "Provera i instalacija Intel VMD/RST drajvera..."
        }
        if (Get-Command Wait-ServisUICooperativePause -ErrorAction SilentlyContinue) {
            Wait-ServisUICooperativePause -CheckpointName "Faza 2 - Intel VMD"
        }

        $vmdCandidates = @()
        foreach ($df in $driverFolders) {
            if (Test-Path $df) {
                try {
                    $vmdDirs = Get-ChildItem -Path $df -Directory -Recurse -ErrorAction SilentlyContinue | Where-Object {
                        $_.Name -match '(?i)vmd|rst|storage|f6flpy'
                    }
                    foreach ($vd in $vmdDirs) { $vmdCandidates += $vd.FullName }
                } catch {}
            }
        }

        if ($vmdCandidates.Count -gt 0) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Pronadjeni namenski Intel VMD/RST storage drajveri ($($vmdCandidates.Count) lokacija). Pokrecem pnputil..." -Level "INFO" -Component "Drivers"
            }
            foreach ($vPath in $vmdCandidates) {
                if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "Preskocena instalacija VMD drajvera na zahtev servisera." -Level "WARN" -Component "Drivers"
                    }
                    break
                }
                try {
                    $vInfs = Get-ChildItem -Path $vPath -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue
                    if ($vInfs -and $vInfs.Count -gt 0) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Instaliram VMD drajvere iz: $vPath ($($vInfs.Count) .inf fajlova)" -Level "STEP" -Component "Drivers"
                        }
                        $null = Invoke-SafePnpUtilAddDriver -Path $vPath -ModelName $phaseCtx.ModelName -LocalSetupDir $LocalSetupDir
                    }
                } catch {}
            }
        }
    }

    # =========================================================================
    # 4. OPŠTA PNP INSTALACIJA PREOSTALIH DRAJVERA - P2.Pnp
    # =========================================================================
    $null = Invoke-WisStep -Phase 2 -StepId "P2.Pnp" -Title "PnP instalacija lokalnih drajvera" -Test {
        if (Test-Path "C:\setup\local-pnp-done.flag") {
            return @{ Done = $true; Reason = "Lokalni PnP drajveri su instalirani" }
        }
        return (Test-WisDeviceManagerClean)
    } -Action {
        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
            Send-IpcProgress -Progress 40 -Phase 2 -PhaseName "Drajveri" -SubPhase "PnP Instalacija" -StatusMessage "Instalacija PnP drajvera preko pnputil.exe..."
        }
        if (Get-Command Wait-ServisUICooperativePause -ErrorAction SilentlyContinue) {
            Wait-ServisUICooperativePause -CheckpointName "Faza 2 - PnP Drajveri"
        }

        $pnpInstalledCount = 0
        foreach ($df in $driverFolders) {
            if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Preskocena PnP instalacija na zahtev servisera." -Level "WARN" -Component "Drivers"
                }
                break
            }
            if (Test-Path $df) {
                try {
                    $allInfs = Get-ChildItem -Path $df -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue
                    if ($allInfs -and $allInfs.Count -gt 0) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Pronadjen paket drajvera u: $df ($($allInfs.Count) .inf datoteka). Pokrecem pnputil..." -Level "INFO" -Component "Drivers"
                        }
                        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                            Send-IpcProgress -Progress 50 -Phase 2 -PhaseName "Drajveri" -SubPhase "PnP Instalacija" -StatusMessage "Instaliram drajvere iz $($df)..."
                        }
                        $null = Invoke-SafePnpUtilAddDriver -Path $df -ModelName $phaseCtx.ModelName -LocalSetupDir $LocalSetupDir
                        $pnpInstalledCount += $allInfs.Count
                    }
                } catch {}
            }
        }
        try {
            if (-not (Test-Path "C:\setup")) { New-Item -Path "C:\setup" -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null }
            Set-Content -Path "C:\setup\local-pnp-done.flag" -Value (Get-Date).ToString("o") -Encoding UTF8 -Force -ErrorAction SilentlyContinue
        } catch {}
        $null = Restore-ServisNetworkConnectivityIfNeeded
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Lokalna PnP instalacija zavrsena (obradjeno ukupno $pnpInstalledCount drajver profila)." -Level "SUCCESS" -Component "Drivers"
        }
    }

    if ($Stage -eq "FastNas") {
        $dmFast = $null
        try {
            if (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue) {
                $dmFast = Test-WisDeviceManagerClean
            }
        } catch {}

        $candFile = Join-Path $LocalSetupDir "driver-stage-candidates.json"
        if ($dmFast -and -not $dmFast.Clean -and $dmFast.ProblemDevices) {
            try {
                if (-not (Test-Path $LocalSetupDir)) {
                    New-Item -Path $LocalSetupDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                }
                $candList = @()
                foreach ($pd in @($dmFast.ProblemDevices)) {
                    $candList += [PSCustomObject]@{
                        Name       = [string]$pd.Name
                        DeviceID   = [string]$pd.DeviceID
                        HardwareID = @($pd.HardwareID)
                        ErrorCode  = $pd.ConfigManagerErrorCode
                        utc        = [datetime]::UtcNow.ToString("o")
                    }
                }
                $candTmp = Join-Path $LocalSetupDir "driver-stage-candidates.tmp"
                $candJson = ConvertTo-Json -InputObject @($candList) -Depth 4
                [System.IO.File]::WriteAllText($candTmp, $candJson, [System.Text.Encoding]::UTF8)
                Move-Item -Path $candTmp -Destination $candFile -Force -ErrorAction SilentlyContinue
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "FastNas: Snimljeno $($candList.Count) kandidata za pozadinski Download-Only u driver-stage-candidates.json." -Level "INFO" -Component "Drivers"
                }
            } catch {}
        } elseif (Test-Path $candFile -ErrorAction SilentlyContinue) {
            Remove-Item -Path $candFile -Force -ErrorAction SilentlyContinue
        }

        $hwData = [ordered]@{
            model  = $phaseCtx.ModelName
            serial = $phaseCtx.SerialNum
        }
        if (Get-Command Send-IpcStatus -ErrorAction SilentlyContinue) {
            Send-IpcStatus -Phase 2 -Progress 95 -SubPhase "FastNas zavrsen" -StatusMessage "Brzi NAS i lokalni drajveri instalirani." -Hw $hwData
        }
        try {
            if (Get-Command Save-DeployStatePhase -ErrorAction SilentlyContinue) {
                Save-DeployStatePhase -Phase 3
            }
        } catch {}
        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
            Send-IpcProgress -Progress 100 -Phase 2 -PhaseName "Drajveri" -SubPhase "Zavrseno" -StatusMessage "Faza 2A (FastNas) uspesno zavrsena."
        }
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "=== FAZA 2A (FastNas) USPESNO ZAVRSENA ===" -Level "SUCCESS" -Component "Phase2"
        }
        $global:LASTEXITCODE = 0
        return
    }

    # =========================================================================
    # 5. DIJAGNOSTIKA I SERVISHUB DRAJVERI - P2.Diag (-NoSkip)
    # =========================================================================
    $null = Invoke-WisStep -Phase 2 -StepId "P2.Diag" -Title "Dijagnostika preostalih uređaja" -NoSkip -Test {
        return @{ Done = $true; Reason = "Dijagnostičko skeniranje uređaja" }
    } -Action {
        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
            Send-IpcProgress -Progress 65 -Phase 2 -PhaseName "Drajveri" -SubPhase "Dijagnostika uredjaja" -StatusMessage "Skeniranje neprepoznatih PnP uređaja..."
        }
        $dmCheck = $null
        if (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue) {
            $dmCheck = Test-WisDeviceManagerClean
        }
        $problemDevices = @()
        if ($dmCheck -and $dmCheck.ProblemDevices) {
            $problemDevices = @($dmCheck.ProblemDevices)
        }
        $problemCount = @($problemDevices).Count

        if ($dmCheck -and -not $dmCheck.Clean) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Detektovano $problemCount problema sa drajverima ($($dmCheck.Reason))." -Level "WARN" -Component "Drivers"
            }
            if (-not $phaseCtx.SkipWU -and (Get-Command Resolve-MissingDriversFromHub -ErrorAction SilentlyContinue)) {
                $hubRes = Resolve-MissingDriversFromHub
                if ($hubRes -and $hubRes.AllResolved -and $hubRes.TotalProblematic -gt 0) {
                    $postDm = Test-WisDeviceManagerClean
                    if ($postDm -and $postDm.Clean) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Svi problematični uređaji su uspešno rešeni preko ServisHub-a. Preskačem Windows Update pretragu." -Level "SUCCESS" -Component "Drivers"
                        }
                        $phaseCtx.SkipWU = $true
                    } else {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            $remReason = if ($postDm -and $postDm.Reason) { $postDm.Reason } else { "preostali uređaji / generički grafički drajver" }
                            Write-ServisLog "Nakon ServisHub drajvera Device Manager još nije potpuno čist ($remReason) — nastavljam sa Windows Update pretragom." -Level "INFO" -Component "Drivers"
                        }
                    }
                }
            }
        } else {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Svi PnP hardverski uredjaji su prepoznati i funkcionalni." -Level "SUCCESS" -Component "Drivers"
            }
            $null = Restore-ServisNetworkConnectivityIfNeeded
            if (-not $phaseCtx.SkipWU) {
                $phaseCtx.SkipWU = $true
            }
        }
    }

    # =========================================================================
    # 6. DRAJVERI PREKO WINDOWS UPDATE-A - P2.WuDrivers
    # =========================================================================
    $null = Invoke-WisStep -Phase 2 -StepId "P2.WuDrivers" -Title "Hardverski drajveri preko Windows Update-a" -Test {
        if (Test-Path "C:\setup\wu-drivers-skipped.flag") {
            return @{ Done = $true; Reason = "Svi uredjaji sa greskom su reseni preko NAS/ServisHub kesa" }
        }
        $dmRes = Test-WisDeviceManagerClean
        if (-not $dmRes) {
            return @{ Done = $false; Reason = "Nije moguce proveriti status Device Manager-a" }
        }
        if (-not $dmRes.Clean) {
            $detailR = if ($dmRes.Reason) { "$($dmRes.Reason)" } else { "Potrebna dodatna instalacija ili restart" }
            return @{ Done = $false; Reason = "Device Manager nije čist: $detailR" }
        }
        return @{ Done = $true; Reason = $dmRes.Reason }
    } -Action {
        if ($phaseCtx.SkipWU) {
            $dmSkipVerify = if (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue) { Test-WisDeviceManagerClean } else { $null }
            if ($dmSkipVerify -and -not $dmSkipVerify.Clean) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "P2.WuDrivers: SkipWU blokiran jer Device Manager nije čist ($($dmSkipVerify.Reason)). Pokrećem Windows Update pretragu." -Level "WARN" -Component "WinUpdate"
                }
                $phaseCtx.SkipWU = $false
            } else {
                try {
                    if (-not (Test-Path "C:\setup")) { New-Item -Path "C:\setup" -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null }
                    Set-Content -Path "C:\setup\wu-drivers-skipped.flag" -Value (Get-Date).ToString("o") -Encoding UTF8 -Force -ErrorAction SilentlyContinue
                } catch {}
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Windows Update drajveri preskočeni jer su svi uređaji već prepoznati ili rešeni preko ServisHub-a." -Level "INFO" -Component "WinUpdate"
                }
                return
            }
        }

        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
            Send-IpcProgress -Progress 75 -Phase 2 -PhaseName "Drajveri" -SubPhase "Windows Update" -StatusMessage "Provera drajvera kroz Windows Update servis..."
        }
        if (Get-Command Wait-ServisUICooperativePause -ErrorAction SilentlyContinue) {
            Wait-ServisUICooperativePause -CheckpointName "Faza 2 - Windows Update Drajveri"
        }

        try {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Pokrecem Microsoft.Update.Session pretragu za hardverske drajvere..." -Level "INFO" -Component "WinUpdate"
            }
            $uSession = New-Object -ComObject Microsoft.Update.Session
            $uSearcher = $uSession.CreateUpdateSearcher()
            $uSearcher.ServerSelection = 2
            $searchResult = $uSearcher.Search("IsInstalled=0 and Type='Driver'")
            $rawDriverUpdates = $searchResult.Updates
            $driverUpdates = [System.Collections.Generic.List[object]]::new()
            if ($rawDriverUpdates -and $rawDriverUpdates.Count -gt 0) {
                for ($fwIdx = 0; $fwIdx -lt $rawDriverUpdates.Count; $fwIdx++) {
                    $candDrv = $rawDriverUpdates.Item($fwIdx)
                    # IMP-134 (Opcija A): Stroga blokada WUA Firmware/BIOS/UEFI/TPM/ME stavki u P2.WuDrivers
                    if (Test-WisWuaFirmwareUpdate -UpdateItem $candDrv) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "[FIRMWARE_BLOCK] [IMP-134] P2.WuDrivers: Blokirana WUA Firmware stavka: $($candDrv.Title)" -Level "WARN" -Component "WinUpdate"
                        }
                        continue
                    }
                    [void]$driverUpdates.Add($candDrv)
                }
            }

            if ($driverUpdates -and $driverUpdates.Count -gt 0) {
                $totalDrv = $driverUpdates.Count
                if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                    Send-IpcProgress -Progress 80 -Phase 2 -PhaseName "Drajveri" -SubPhase "Windows Update" -StatusMessage "Preuzimanje i instalacija $totalDrv drajvera..."
                }

                $batchDlColl = New-Object -ComObject Microsoft.Update.UpdateColl
                for ($bIdx = 0; $bIdx -lt $totalDrv; $bIdx++) {
                    $bDrv = $driverUpdates[$bIdx]
                    if (-not $bDrv.EulaAccepted) {
                        try { $bDrv.AcceptEula() } catch {}
                    }
                    if (-not $bDrv.IsDownloaded) {
                        $batchDlColl.Add($bDrv) | Out-Null
                    }
                }

                try {
                    if (-not (Test-Path "HKLM:\SOFTWARE\WIS")) { New-Item -Path "HKLM:\SOFTWARE\WIS" -Force -ErrorAction SilentlyContinue | Out-Null }
                    Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuActive" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
                } catch {}

                try {
                    if ($batchDlColl.Count -gt 0) {
                        try {
                            $swBatchDl = [System.Diagnostics.Stopwatch]::StartNew()
                            $batchDownloader = $uSession.CreateUpdateDownloader()
                            $batchDownloader.Updates = $batchDlColl
                            $batchDownloader.Download() | Out-Null
                            $swBatchDl.Stop()
                            if (Get-Command Add-WisBenchmarkTransfer -ErrorAction SilentlyContinue) {
                                $dlItemsCount = 0
                                for ($bi = 0; $bi -lt $batchDlColl.Count; $bi++) {
                                    $bItem = $batchDlColl.Item($bi)
                                    if ($bItem.IsDownloaded) {
                                        $dlItemsCount++
                                    }
                                }
                                if ($dlItemsCount -gt 0) {
                                    $perItemDurMs = $swBatchDl.Elapsed.TotalMilliseconds / [double]$dlItemsCount
                                    for ($bi = 0; $bi -lt $batchDlColl.Count; $bi++) {
                                        $bItem = $batchDlColl.Item($bi)
                                        if ($bItem.IsDownloaded) {
                                            $bBytes = [long]0
                                            try { if ($bItem.MaxDownloadSize) { $bBytes = [long]$bItem.MaxDownloadSize } } catch {}
                                            Add-WisBenchmarkTransfer -Source "wan_miss" -Category "driver" -Bytes $bBytes -DurationMs $perItemDurMs -ItemName $bItem.Title | Out-Null
                                        }
                                    }
                                }
                            }
                        } catch {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "P2.WuDrivers: Batch preuzimanje WU drajvera prijavilo upozorenje: $($_.Exception.Message)" -Level "WARN" -Component "WinUpdate"
                            }
                        }
                    }

                    $consecutiveNotAllowed = 0
                    $consecutivePnpTimeout = 0
                    for ($dIdx = 0; $dIdx -lt $totalDrv; $dIdx++) {
                        $drv = $driverUpdates[$dIdx]
                        $drvNum = $dIdx + 1

                        $drvPct = [math]::Min(94, 80 + [math]::Round(($dIdx / $totalDrv) * 14))
                        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                            Send-IpcProgress -Progress $drvPct -Phase 2 -PhaseName "Drajveri" -SubPhase "Windows Update ($drvNum/$totalDrv)" -StatusMessage "Instaliram: $($drv.Title)"
                        }

                        $drvInstalledOk = $false
                        $lastDrvHResult = ""
                        for ($drvTry = 1; $drvTry -le 2; $drvTry++) {
                            try {
                                $singleColl = New-Object -ComObject Microsoft.Update.UpdateColl
                                $singleColl.Add($drv) | Out-Null

                                if (-not $drv.IsDownloaded) {
                                    $swSingleDl = [System.Diagnostics.Stopwatch]::StartNew()
                                    $downloader = $uSession.CreateUpdateDownloader()
                                    $downloader.Updates = $singleColl
                                    $downloader.Download() | Out-Null
                                    $swSingleDl.Stop()
                                    if ($drv.IsDownloaded -and (Get-Command Add-WisBenchmarkTransfer -ErrorAction SilentlyContinue)) {
                                        $drvBytes = [long]0
                                        try { if ($drv.MaxDownloadSize) { $drvBytes = [long]$drv.MaxDownloadSize } } catch {}
                                        Add-WisBenchmarkTransfer -Source "wan_miss" -Category "driver" -Bytes $drvBytes -DurationMs $swSingleDl.Elapsed.TotalMilliseconds -ItemName $drv.Title | Out-Null
                                    }
                                }

                                $installer = $uSession.CreateUpdateInstaller()
                                $installer.Updates = $singleColl
                                $installer.ForceQuiet = $true
                                $instRes = $installer.Install()
                                $resCode = if ($instRes) { [int]$instRes.ResultCode } else { -1 }
                                $hResHex = ""
                                try {
                                    if ($instRes) {
                                        $uRes0 = $instRes.GetUpdateResult(0)
                                        if ($uRes0) { $hResHex = ("0x{0:X8}" -f $uRes0.HResult) }
                                    }
                                } catch {}
                                $lastDrvHResult = $hResHex

                                if ($resCode -in @(2, 3)) {
                                    $drvInstalledOk = $true
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "P2.WuDrivers ($drvNum/$totalDrv): Instalirano '$($drv.Title)' (ResultCode: $resCode, HResult: $hResHex, RebootRequired: $($instRes.RebootRequired))." -Level "INFO" -Component "WinUpdate"
                                    }
                                    break
                                } else {
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "P2.WuDrivers ($drvNum/$totalDrv): Neuspeh '$($drv.Title)' na pokusaju $drvTry/2 (ResultCode: $resCode, HResult: $hResHex)." -Level "WARN" -Component "WinUpdate"
                                    }
                                    if ($hResHex -in @("0x80248007", "0x80070103", "0x800701E0", "0x800701E2")) {
                                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                            Write-ServisLog "P2.WuDrivers ($drvNum/$totalDrv): Permanentni ili PnP-lock kod ($hResHex) za '$($drv.Title)' — preskacem nepotreban retry." -Level "INFO" -Component "WinUpdate"
                                        }
                                        break
                                    }
                                }
                            } catch {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "P2.WuDrivers ($drvNum/$totalDrv): Izuzetak pri instalaciji '$($drv.Title)' (pokusaj $drvTry/2): $($_.Exception.Message)" -Level "WARN" -Component "WinUpdate"
                                }
                            }
                            if (-not $drvInstalledOk -and $drvTry -lt 2) {
                                $waitRetrySec = if ($lastDrvHResult -eq "0x80240016") { 12 } else { 3 }
                                Start-Sleep -Seconds $waitRetrySec
                            }
                        }

                        if ($drvInstalledOk) {
                            $consecutiveNotAllowed = 0
                            $consecutivePnpTimeout = 0
                        } elseif ($lastDrvHResult -in @("0x800701E0", "0x800701E2")) {
                            $consecutiveNotAllowed = 0
                            $consecutivePnpTimeout++
                            if ($consecutivePnpTimeout -ge 2) {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "P2.WuDrivers: Detektovano $consecutivePnpTimeout uzastopna PnP timeout koda ($lastDrvHResult). Kontrolisani restart ce osloboditi PnP stek — prekidam dalju WU petlju." -Level "WARN" -Component "WinUpdate"
                                }
                                break
                            }
                        } elseif ($lastDrvHResult -eq "0x80240016") {
                            $consecutivePnpTimeout = 0
                            $consecutiveNotAllowed++
                            if ($consecutiveNotAllowed -ge 3) {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "P2.WuDrivers: Detektovano 3 uzastopne greske 0x80240016 (WU servis ceka restart ili drugu instalaciju). Prekidam dalju petlju drajvera; preostale stavke ce dovrsiti pozadinski WU ili prolaz nakon restarta." -Level "WARN" -Component "WinUpdate"
                                }
                                break
                            }
                        } else {
                            $consecutiveNotAllowed = 0
                            $consecutivePnpTimeout = 0
                        }
                    }
                } finally {
                    try {
                        Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuActive" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
                    } catch {}
                }
            }
        } catch {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Windows Update pretraga drajvera nije uspela: $($_.Exception.Message)" -Level "WARN" -Component "WinUpdate"
            }
        }
    }

    # Provera i eventualni oporavak mrezne konekcije pre dopunske Hub rezolucije i berbe drajvera
    $null = Restore-ServisNetworkConnectivityIfNeeded

    # Ako Device Manager i dalje nije cist nakon P2.WuDrivers, ponovi Resolve-MissingDriversFromHub (novi child uredjaji / kesirani paketi)
    try {
        if ((Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue) -and (Get-Command Resolve-MissingDriversFromHub -ErrorAction SilentlyContinue)) {
            $postWuDm = Test-WisDeviceManagerClean
            if ($postWuDm -and -not $postWuDm.Clean) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-Phase2Drivers: Device Manager nije cist posle P2.WuDrivers ($($postWuDm.Reason)) — pokrecem dopunski Resolve-MissingDriversFromHub..." -Level "INFO" -Component "Drivers"
                }
                $null = Resolve-MissingDriversFromHub
            }
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-Phase2Drivers: Upozorenje pri dopunskom Resolve-MissingDriversFromHub: $($_.Exception.Message)" -Level "WARN" -Component "Drivers"
        }
    }

    # Samouceca berba hardverskih drajvera u <Model>.tar na TrueNAS serveru samo ako je Device Manager cist
    try {
        $harvestReadyCheck = Test-WisDeviceManagerReadyForHarvest
        if ($harvestReadyCheck.Ready) {
            Export-ServisHardwareDrivers
        } else {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-Phase2Drivers: Device Manager nije cist ($($harvestReadyCheck.Reason)) — odlazem berbu <Model>.tar za kraj Faze 6!" -Level "WARN" -Component "DriverHarvest"
            }
            try {
                if (-not (Test-Path "C:\setup")) { New-Item -Path "C:\setup" -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null }
                Set-Content -Path "C:\setup\driver-harvest-deferred.flag" -Value (Get-Date).ToString("o") -Encoding UTF8 -Force -ErrorAction SilentlyContinue
            } catch {}
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-Phase2Drivers: Upozorenje pri berbi drajvera: $($_.Exception.Message)" -Level "WARN" -Component "DriverHarvest"
        }
    }

    # Slanje azuriranog hardverskog statusa ka UI-ju
    $hwData = [ordered]@{
        model  = $phaseCtx.ModelName
        serial = $phaseCtx.SerialNum
    }
    if (Get-Command Send-IpcStatus -ErrorAction SilentlyContinue) {
        Send-IpcStatus -Phase 2 -Progress 95 -SubPhase "Verifikacija" -StatusMessage "Hardverski drajveri usklađeni." -Hw $hwData
    }

    # Perzistencija stanja u deploy-state.json
    try {
        if (Get-Command Save-DeployStatePhase -ErrorAction SilentlyContinue) {
            Save-DeployStatePhase -Phase 3
        }
    } catch {}

    # Pokretanje pozadinskog Windows Update radnika odmah nakon Koraka 2
    try {
        Start-BackgroundWindowsUpdateWorker
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Upozorenje pri pokretanju pozadinskog Windows Update radnika nakon Faze 2: $($_.Exception.Message)" -Level "WARN" -Component "WinUpdate"
        }
    }

    if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
        Send-IpcProgress -Progress 100 -Phase 2 -PhaseName "Drajveri" -SubPhase "Završeno" -StatusMessage "Faza 2 uspešno završena. Pozadinski Windows Update nastavlja rad u pozadini."
    }
    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "=== FAZA 2 USPESNO ZAVRSENA: Drajveri su integrisani, pozadinski Windows Update pokrenut ===" -Level "SUCCESS" -Component "Phase2"
    }

    $global:LASTEXITCODE = 0
}


function Write-BackgroundWuStatus {
    [CmdletBinding()]
    param(
        [string]$Status = "IDLE",
        [string]$PhaseText = "",
        [string]$PhaseTextZh = "",
        [int]$FoundCount = 0,
        [int]$DownloadedCount = 0,
        [int]$InstalledCount = 0,
        [int]$PendingDriverCount = 0,
        [bool]$InstallingDriver = $false,
        [bool]$RebootRequired = $false,
        [int]$WorkerPid = 0
    )

    try {
        $setupDir = "C:\setup"
        if (-not (Test-Path $setupDir)) {
            New-Item -Path $setupDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
        }
        $statusFile = Join-Path $setupDir "wu-bg-status.json"
        $tempFile = Join-Path $setupDir "wu-bg-status.tmp"

        $effectivePid = if ($WorkerPid -gt 0) { $WorkerPid } else { $PID }
        $safePendingDrivers = [int]([Math]::Max(0, $PendingDriverCount))
        $payload = [ordered]@{
            status               = $Status
            phase_text           = $PhaseText
            phase_text_zh        = $(if ($PhaseTextZh) { $PhaseTextZh } else { $PhaseText })
            found_count          = $FoundCount
            downloaded_count     = $DownloadedCount
            installed_count      = $InstalledCount
            pending_driver_count = $safePendingDrivers
            installing_driver    = [bool]$InstallingDriver
            reboot_required      = [bool]$RebootRequired
            pid                  = $effectivePid
            updated_at           = [datetime]::UtcNow.ToString("o")
        }

        $json = $payload | ConvertTo-Json -Depth 4 -Compress
        [System.IO.File]::WriteAllText($tempFile, $json, [System.Text.Encoding]::UTF8)
        Move-Item -Path $tempFile -Destination $statusFile -Force -ErrorAction SilentlyContinue
    } catch {}
}

function Start-BackgroundWindowsUpdateWorker {
    <#
    .SYNOPSIS
        Pokrece asinhroni pozadinski Windows Update proces odmah nakon Faze 2.
    .DESCRIPTION
        Proces radi u pozadini dok se izvrsavaju Faze 3 (Optimizacija), 4 (Programi) i 5 (Stres test).
        Vrsi Search i Download zakrpa/drajvera bez drzanja MSI mutexa, a samu instalaciju koordinisano
        izvodi kada MSI instalator nije zauzet, cime se eliminise cekanje na kraju u Fazi 6.
    #>
    [CmdletBinding()]
    param()

    $statusFile = "C:\setup\wu-bg-status.json"
    if (Test-Path $statusFile) {
        try {
            $raw = Get-Content -Path $statusFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
            if ($raw) {
                $existing = ConvertFrom-Json -InputObject $raw -ErrorAction SilentlyContinue
                if ($existing) {
                    $exStatus = "$($existing.status)".ToUpperInvariant()
                    $exPid = if ($null -ne $existing.pid) { [int]$existing.pid } else { 0 }
                    if ($exStatus -in @("COMPLETED", "SKIPPED")) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Start-BackgroundWindowsUpdateWorker: Pozadinski Windows Update je vec zavrsen ($exStatus)." -Level "INFO" -Component "BgWinUpdate"
                        }
                        return $true
                    }
                    if ($exPid -gt 0 -and $exStatus -in @("STARTING", "SEARCHING", "DOWNLOADING", "WAITING_MSI", "INSTALLING", "HARVESTING")) {
                        $alive = Get-Process -Id $exPid -ErrorAction SilentlyContinue
                        if ($alive) {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "Start-BackgroundWindowsUpdateWorker: Pozadinski Windows Update radnik je vec aktivan (PID: $exPid, Status: $exStatus)." -Level "INFO" -Component "BgWinUpdate"
                            }
                            return $true
                        }
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Start-BackgroundWindowsUpdateWorker: Prethodni pozadinski radnik (PID: $exPid, Status: $exStatus) je prekinut (verovatno tokom restarta). Pokrecem novog radnika..." -Level "WARN" -Component "BgWinUpdate"
                        }
                    }
                }
            }
        } catch {}
    }

    try {
        if (Test-Path "C:\setup\wu-secondpass-done.flag") {
            Remove-Item -Path "C:\setup\wu-secondpass-done.flag" -Force -ErrorAction SilentlyContinue
        }
    } catch {}

    $modDir = $PSScriptRoot
    if (-not $modDir -or -not (Test-Path (Join-Path $modDir "WIS.Update.psm1"))) {
        $modDirCandidates = @(
            "C:\setup\Skripte\Modules",
            "C:\setup\Modules"
        )
        $modDir = $modDirCandidates | Where-Object { Test-Path (Join-Path $_ "WIS.Update.psm1") } | Select-Object -First 1
    }

    if (-not $modDir) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Start-BackgroundWindowsUpdateWorker: Direktorijum modula nije pronadjen." -Level "WARN" -Component "BgWinUpdate"
        }
        return $false
    }

    Write-BackgroundWuStatus -Status "STARTING" -PhaseText "Pokretanje pozadinskog Windows Update-a..."

    $workerCmd = @"
`$ErrorActionPreference = 'Continue'
try {
    Import-Module '$modDir\WIS.Core.psm1' -Force -DisableNameChecking -ErrorAction SilentlyContinue
    Import-Module '$modDir\WIS.Apps.psm1' -Force -DisableNameChecking -ErrorAction SilentlyContinue
    Import-Module '$modDir\WIS.Hardware.psm1' -Force -DisableNameChecking -ErrorAction SilentlyContinue
    Import-Module '$modDir\WIS.Update.psm1' -Force -DisableNameChecking -ErrorAction SilentlyContinue
    Invoke-BackgroundWindowsUpdateWorker
} catch {
    Write-BackgroundWuStatus -Status 'WARN' -PhaseText ('Upozorenje u pozadinskom WU: ' + `$_.Exception.Message)
}
"@

    $encodedCmd = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($workerCmd))
    try {
        $bgProc = Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-EncodedCommand", $encodedCmd) -WindowStyle Hidden -PassThru -ErrorAction Stop
        if ($bgProc) {
            Write-BackgroundWuStatus -Status "STARTING" -PhaseText "Pozadinski Windows Update pokrenut (pretraga kataloga)..." -WorkerPid $bgProc.Id
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Pokrenut pozadinski Windows Update radnik nakon Faze 2 (PID: $($bgProc.Id))." -Level "SUCCESS" -Component "BgWinUpdate"
            }
            return $true
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Greska pri pokretanju pozadinskog Windows Update procesa: $($_.Exception.Message)" -Level "WARN" -Component "BgWinUpdate"
        }
    }
    return $false
}

function Invoke-BackgroundWindowsUpdateWorker {
    <#
    .SYNOPSIS
        Izvrsava pozadinski Windows Update (Search -> Download -> MSI-safe Install) paralelno sa Fazama 3, 4 i 5.
    #>
    [CmdletBinding()]
    param()

    Write-BackgroundWuStatus -Status "SEARCHING" -PhaseText "Pozadinski WU: Pretraga kataloga..." -WorkerPid $PID
    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Zapocinjem pozadinsku pretragu Windows Update kataloga (PID: $PID)..." -Level "STEP" -Component "BgWinUpdate"
    }

    $hasNet = $false
    try {
        if (Get-Command Test-Internet -ErrorAction SilentlyContinue) {
            $hasNet = Test-Internet
        } else {
            $hasNet = [bool](Test-Connection -ComputerName "8.8.8.8" -Count 1 -Quiet -ErrorAction SilentlyContinue)
        }
    } catch {
        $hasNet = $false
    }

    if (-not $hasNet) {
        Write-BackgroundWuStatus -Status "SKIPPED" -PhaseText "Pozadinski WU: Preskoceno (nema internet veze)" -WorkerPid $PID
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Nema internet konekcije, preskacem pozadinski Windows Update." -Level "WARN" -Component "BgWinUpdate"
        }
        return
    }

    try {
        Start-Process "usoclient.exe" -ArgumentList "StartInteractiveScan" -WindowStyle Hidden -ErrorAction SilentlyContinue
    } catch {}
    Start-Sleep -Seconds 2

    # Registracija Microsoft Update servisa (obuhvata Office, .NET, drajvere i sistemske zakrpe)
    $muServiceId = "7971f918-a847-4430-9279-4a52d1efe18d"
    $isMuRegistered = $false
    try {
        $svcMgr = New-Object -ComObject Microsoft.Update.ServiceManager
        $svcMgr.ClientApplicationID = "WIS Servis Toolkit"
        foreach ($svc in $svcMgr.Services) {
            if ($svc.ServiceID -eq $muServiceId) { $isMuRegistered = $true; break }
        }
        if (-not $isMuRegistered) {
            $svcMgr.AddService2($muServiceId, 7, "") | Out-Null
            $isMuRegistered = $true
        }
    } catch { $isMuRegistered = $false }

    $wuMode = Get-WUConfigMode
    $totalFoundAll = 0
    $totalDownloadedAll = 0
    $totalInstalledAll = 0
    $pendingDriverCount = 0
    $installingDriver = $false
    $rebootReq = $false
    $harvestUpdates = @()

    for ($bgCycle = 1; $bgCycle -le 2; $bgCycle++) {
        if ($bgCycle -gt 1) {
            Write-BackgroundWuStatus -Status "SEARCHING" -PhaseText "Pozadinski WU: Dodatna provera kataloga (krug $bgCycle/2)..." -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount 0 -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
            try { Start-Process "usoclient.exe" -ArgumentList "StartInteractiveScan" -WindowStyle Hidden -ErrorAction SilentlyContinue } catch {}
            Start-Sleep -Seconds 3
        }

        $uSession = $null
        $searchResult = $null
        try {
            $uSession = New-Object -ComObject Microsoft.Update.Session
            $uSearcher = $uSession.CreateUpdateSearcher()
            $uSearcher.Online = $true
            if ($isMuRegistered) {
                $uSearcher.ServerSelection = 3
                $uSearcher.ServiceID = $muServiceId
            } else {
                $uSearcher.ServerSelection = 2
            }
            $searchResult = $uSearcher.Search("IsInstalled=0 and IsHidden=0")
        } catch {
            try {
                $uSearcher.ServerSelection = 2
                $searchResult = $uSearcher.Search("IsInstalled=0 and IsHidden=0")
            } catch {
                try {
                    $uSearcher.ServerSelection = 0
                    $searchResult = $uSearcher.Search("IsInstalled=0 and IsHidden=0")
                } catch {
                    $errStr = $_.Exception.Message
                    if ($bgCycle -eq 1 -and $totalInstalledAll -eq 0) {
                        Write-BackgroundWuStatus -Status "WARN" -PhaseText "Pozadinski WU: Katalog trenutno nedostupan" -PendingDriverCount 0 -InstallingDriver $false -WorkerPid $PID
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Pretraga kataloga nije uspela ($errStr)." -Level "WARN" -Component "BgWinUpdate"
                        }
                        return
                    }
                    break
                }
            }
        }

        $rawCount = if ($searchResult -and $searchResult.Updates) { $searchResult.Updates.Count } else { 0 }
        if ($rawCount -eq 0) {
            if ($bgCycle -eq 1 -and $totalInstalledAll -eq 0) {
                Write-BackgroundWuStatus -Status "COMPLETED" -PhaseText "Pozadinski WU: Sistem je azuran (0 zakrpa)" -FoundCount 0 -DownloadedCount 0 -InstalledCount 0 -PendingDriverCount 0 -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Sistem je u potpunosti azuran (0 zaostalih zakrpa)." -Level "SUCCESS" -Component "BgWinUpdate"
                }
                return
            }
            break
        }

        $filteredUpdates = @()
        $cycleDriverFlags = @()
        $cycleDriverCount = 0
        for ($i = 0; $i -lt $rawCount; $i++) {
            $u = $searchResult.Updates.Item($i)
            # IMP-134 (Opcija A): Stroga blokada WUA Firmware/BIOS/UEFI/TPM/ME stavki u pozadinskom WU radniku
            if (Test-WisWuaFirmwareUpdate -UpdateItem $u) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "[FIRMWARE_BLOCK] [IMP-134] Invoke-BackgroundWindowsUpdateWorker: Blokirana WUA Firmware stavka: $($u.Title)" -Level "WARN" -Component "BgWinUpdate"
                }
                continue
            }
            $isDrv = [bool](Test-IsDriverUpdate -UpdateItem $u)
            $isCum = [bool](Test-IsCumulativeUpdate -UpdateItem $u)

            $includeItem = $false
            if ($wuMode -eq "DriversOnly") {
                if ($isDrv -and (-not $isCum)) { $includeItem = $true }
            } elseif ($wuMode -eq "SkipCumulative") {
                if (-not $isCum) { $includeItem = $true }
            } else {
                $includeItem = $true
            }

            if ($includeItem) {
                if (-not $u.EulaAccepted) {
                    try { $u.AcceptEula() } catch {}
                }
                $filteredUpdates += $u
                $cycleDriverFlags += $isDrv
                if ($isDrv) {
                    $cycleDriverCount++
                }
            }
        }

        $cycleCount = $filteredUpdates.Count
        if ($cycleCount -eq 0) {
            if ($bgCycle -eq 1 -and $totalInstalledAll -eq 0) {
                Write-BackgroundWuStatus -Status "COMPLETED" -PhaseText "Pozadinski WU: Azurno za rezim $wuMode (0 zakrpa)" -FoundCount 0 -DownloadedCount 0 -InstalledCount 0 -PendingDriverCount 0 -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Nakon filtera ($wuMode) nema dodatnih zakrpa (0)." -Level "SUCCESS" -Component "BgWinUpdate"
                }
                return
            }
            break
        }

        $totalFoundAll += $cycleCount
        $pendingDriverCount = $cycleDriverCount
        $installingDriver = $false
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker (krug $bgCycle): Pronadjeno $cycleCount stavki (drajveri: $pendingDriverCount, rezim: $wuMode). Zapocinjem pozadinsko preuzimanje..." -Level "INFO" -Component "BgWinUpdate"
        }

        # FAZA A: Pozadinsko preuzimanje (Download ne drzi MSI mutex - radi 100% paralelno sa Fazama 3 i 4)
        for ($idx = 0; $idx -lt $cycleCount; $idx++) {
            $item = $filteredUpdates[$idx]
            $num = $idx + 1
            Write-BackgroundWuStatus -Status "DOWNLOADING" -PhaseText "Pozadinski WU: Preuzimanje ($($totalDownloadedAll + 1)/$totalFoundAll)..." -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount $pendingDriverCount -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID

            if (-not $item.IsDownloaded) {
                try {
                    $dlColl = New-Object -ComObject Microsoft.Update.UpdateColl
                    $dlColl.Add($item) | Out-Null
                    $downloader = $uSession.CreateUpdateDownloader()
                    $downloader.Updates = $dlColl
                    $downloader.Download() | Out-Null
                } catch {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Upozorenje pri preuzimanju '$($item.Title)': $($_.Exception.Message)" -Level "WARN" -Component "BgWinUpdate"
                    }
                }
            }
            $totalDownloadedAll++
            Write-BackgroundWuStatus -Status "DOWNLOADING" -PhaseText "Pozadinski WU: Preuzeto ($totalDownloadedAll/$totalFoundAll)" -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount $pendingDriverCount -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
        }

        # FAZA B: Koordinisana instalacija (ceka slobodan MSI instalator da ne izazove Error 1618 u Fazi 4)
        $cycleInstalledOk = 0
        for ($idx = 0; $idx -lt $cycleCount; $idx++) {
            $item = $filteredUpdates[$idx]
            $itemIsDriver = if ($idx -lt $cycleDriverFlags.Count) { [bool]$cycleDriverFlags[$idx] } else { [bool](Test-IsDriverUpdate -UpdateItem $item) }

            $waitCycles = 0
            while ($waitCycles -lt 300) {
                if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
                    break
                }
                $msiBusy = $false
                try {
                    $p4Flag = (Get-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "Phase4Active" -ErrorAction SilentlyContinue).Phase4Active
                    if ($p4Flag -eq 1) {
                        $msiBusy = $true
                    }
                } catch {}
                if (-not $msiBusy) {
                    try {
                        $activeAppInstallers = Get-Process -Name "msiexec", "AcroPro*", "ChromeSetup*", "windowsdesktop-runtime*", "aspnetcore-runtime*", "VC_redist*" -ErrorAction SilentlyContinue
                        if ($activeAppInstallers -and @($activeAppInstallers).Count -gt 1) {
                            $msiBusy = $true
                        }
                    } catch {}
                }

                if (-not $msiBusy) {
                    try {
                        $mutex = $null
                        if ([System.Threading.Mutex]::TryOpenExisting("Global\_MSIExecute", [ref]$mutex)) {
                            $msiBusy = $true
                            $mutex.Close()
                        }
                    } catch {}
                }

                if (-not $msiBusy) { break }
                Write-BackgroundWuStatus -Status "WAITING_MSI" -PhaseText "Pozadinski WU: Preuzeto ($totalDownloadedAll/$totalFoundAll) - ceka MSI instalator..." -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount $pendingDriverCount -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
                Start-Sleep -Seconds 3
                $waitCycles++
            }

            $installingDriver = $itemIsDriver
            Write-BackgroundWuStatus -Status "INSTALLING" -PhaseText "Pozadinski WU: Instalacija ($($totalInstalledAll + 1)/$totalFoundAll)..." -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount $pendingDriverCount -InstallingDriver $installingDriver -RebootRequired $rebootReq -WorkerPid $PID

            try {
                if (-not (Test-Path "HKLM:\SOFTWARE\WIS")) {
                    New-Item -Path "HKLM:\SOFTWARE\WIS" -Force -ErrorAction SilentlyContinue | Out-Null
                }
                Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuActive" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue

                $instColl = New-Object -ComObject Microsoft.Update.UpdateColl
                $instColl.Add($item) | Out-Null
                $installer = $uSession.CreateUpdateInstaller()
                $installer.Updates = $instColl
                $installer.ForceQuiet = $true
                $instRes = $installer.Install()

                if ($instRes) {
                    if ($instRes.RebootRequired) { $rebootReq = $true }
                    if ($instRes.ResultCode -in @(2, 3)) {
                        $cycleInstalledOk++
                        $totalInstalledAll++
                    }
                }
            } catch {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Upozorenje pri instalaciji '$($item.Title)': $($_.Exception.Message)" -Level "WARN" -Component "BgWinUpdate"
                }
            } finally {
                Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuActive" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
                if ($itemIsDriver -and $pendingDriverCount -gt 0) {
                    $pendingDriverCount--
                }
                $installingDriver = $false
            }

            Write-BackgroundWuStatus -Status "INSTALLING" -PhaseText "Pozadinski WU: Instalirano ($totalInstalledAll/$totalFoundAll)" -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount $pendingDriverCount -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
        }

        $harvestUpdates += $filteredUpdates
        if ($cycleInstalledOk -eq 0) {
            break
        }
    }

    if ($harvestUpdates -and $harvestUpdates.Count -gt 0) {
        Write-BackgroundWuStatus -Status "HARVESTING" -PhaseText "Pozadinski WU: Arhiviranje novih zakrpa na NAS..." -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount 0 -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
        try {
            Export-ServisWindowsUpdates -Updates $harvestUpdates
        } catch {}
    }

    if ($totalFoundAll -gt 0 -and $totalInstalledAll -eq 0) {
        Write-BackgroundWuStatus -Status "WARN" -PhaseText "Pozadinski WU: Nijedna zakrpa nije instalirana (0/$totalFoundAll)" -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount 0 -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Pronadjeno $totalFoundAll zakrpi, ali nijedna nije instalirana (0/$totalFoundAll) — obelezeno kao WARN za Invoke-WindowsUpdateSecondPass." -Level "WARN" -Component "BgWinUpdate"
        }
    } else {
        Write-BackgroundWuStatus -Status "COMPLETED" -PhaseText "Pozadinski WU: Zavrseno ($totalInstalledAll/$totalFoundAll instalirano)" -FoundCount $totalFoundAll -DownloadedCount $totalDownloadedAll -InstalledCount $totalInstalledAll -PendingDriverCount 0 -InstallingDriver $false -RebootRequired $rebootReq -WorkerPid $PID
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-BackgroundWindowsUpdateWorker: Pozadinski Windows Update uspesno zavrsen (Instalirano: $totalInstalledAll/$totalFoundAll, RebootRequired: $rebootReq)." -Level "SUCCESS" -Component "BgWinUpdate"
        }
    }
}


function Invoke-WindowsUpdateSecondPass {
    <#
    .SYNOPSIS
        Proverava status pozadinskog Windows Update radnika (pokrenutog nakon Faze 2) ili vrsi dopunsku proveru.
    .DESCRIPTION
        U novom redizajniranom toku, pozadinski Windows Update krece odmah nakon Faze 2 i radi tokom Faza 3, 4 i 5.
        Kada proces stigne u Fazu 6, ova funkcija proverava C:\setup\wu-bg-status.json:
        - Ako je pozadinski WU vec zavrsen (COMPLETED / SKIPPED / WARN), odmah prelazi na zavrsnu WUA proveru.
        - Ako pozadinski WU upravo privodi kraju instalaciju, saceka njegovo kompletiranje (do 45s) pre zavrsne WUA provere.
    .COMPATIBILITY
        Windows PowerShell 5.1+
    #>
    [CmdletBinding()]
    param(
        [int]$TimeoutSeconds = 300
    )

    $bgStatusFile = "C:\setup\wu-bg-status.json"
    $bgPreInstalled = 0
    $bgPreFound = 0
    $bgPreReboot = $false
    $bgNeedFinalVerify = $true

    if (Test-Path $bgStatusFile) {
        $waitSw = [System.Diagnostics.Stopwatch]::StartNew()
        while ($waitSw.Elapsed.TotalSeconds -lt 45) {
            if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-WindowsUpdateSecondPass: Operater zatrazio preskakanje cekanja na pozadinski WU." -Level "WARN" -Component "Update"
                }
                $bgNeedFinalVerify = $false
                break
            }

            try {
                $rawBg = Get-Content -Path $bgStatusFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
                if ($rawBg) {
                    $bgObj = ConvertFrom-Json -InputObject $rawBg -ErrorAction SilentlyContinue
                    if ($bgObj) {
                        $st = "$($bgObj.status)".ToUpperInvariant()
                        $bgPreInstalled = if ($null -ne $bgObj.installed_count) { [int]$bgObj.installed_count } else { 0 }
                        $bgPreFound = if ($null -ne $bgObj.found_count) { [int]$bgObj.found_count } else { 0 }
                        $bgPreReboot = [bool]$bgObj.reboot_required
                        $pText = "$($bgObj.phase_text)"

                        if ($st -in @("COMPLETED", "SKIPPED", "WARN")) {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "Invoke-WindowsUpdateSecondPass: Pozadinski Windows Update prijavio status '$st' ($bgPreInstalled/$bgPreFound). Pokrecem zavrsnu WUA verifikaciju zaostalih ili naknadno otkljucanih azuriranja (Office/.NET/drajveri)..." -Level "INFO" -Component "Update"
                            }
                            break
                        }

                        # Proveri da li je pozadinski proces jos uvek aktivan
                        $bgPid = if ($null -ne $bgObj.pid) { [int]$bgObj.pid } else { 0 }
                        $procAlive = if ($bgPid -gt 0) { [bool](Get-Process -Id $bgPid -ErrorAction SilentlyContinue) } else { $false }
                        if (-not $procAlive) {
                            # Proces je prekinut (npr. tokom restarta u Fazi 3) pre nego sto je zavrsio - NIKAKO ne upisivati lazni COMPLETED!
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "Invoke-WindowsUpdateSecondPass: Pozadinski Windows Update radnik (PID: $bgPid, status: $st, instalirano: $bgPreInstalled/$bgPreFound) je prekinut pre zavrsetka. Prelazim na direktno WUA skeniranje i instalaciju u Fazi 6." -Level "WARN" -Component "Update"
                            }
                            break
                        }

                        $el = [int]$waitSw.Elapsed.TotalSeconds
                        if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                            Send-IpcProgress -Progress 9 -Phase 6 -PhaseName "Zavrsetak" -SubPhase "Pozadinski WU (${el}s)" -StatusMessage "$pText"
                        }
                    }
                }
            } catch {}

            Start-Sleep -Seconds 2
        }

        if (-not $bgNeedFinalVerify) {
            return @{
                Success        = $true
                InstalledCount = $bgPreInstalled
                RebootRequired = $bgPreReboot
                Message        = "Preskoceno na zahtev operatera."
            }
        }
    }

    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "=== POKRECEM ZAVRSNU PROVERU I DRUGI PROLAZ (DUAL-PASS) WINDOWS UPDATE-A ===" -Level "STEP" -Component "Update"
    }
    if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
        Send-IpcProgress -Progress 8 -Phase 6 -PhaseName "Zavrsetak" -SubPhase "Dual-Pass Update" -StatusMessage "Skeniranje zaostalih kumulativnih zakrpi, Office i driver azuriranja..."
    }

    # Provera internet konekcije
    $hasNet = $false
    try {
        if (Get-Command Test-Internet -ErrorAction SilentlyContinue) {
            $hasNet = Test-Internet
        } else {
            $pingTest = Test-Connection -ComputerName "8.8.8.8" -Count 1 -Quiet -ErrorAction SilentlyContinue
            $hasNet = [bool]$pingTest
        }
    } catch {
        $hasNet = $false
    }

    if (-not $hasNet) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-WindowsUpdateSecondPass: Nema internet konekcije. Preskacem drugi prolaz Windows Update-a." -Level "WARN" -Component "Update"
        }
        return @{
            Success        = $true
            InstalledCount = $bgPreInstalled
            RebootRequired = $bgPreReboot
            Message        = "Preskoceno - nema internet konekcije."
        }
    }

    # 1. Osvezavanje Windows Update servisa i registracija Microsoft Update kataloga
    try {
        Start-Process "usoclient.exe" -ArgumentList "StartInteractiveScan" -WindowStyle Hidden -ErrorAction SilentlyContinue
    } catch {}
    Start-Sleep -Seconds 3

    $muServiceId = "7971f918-a847-4430-9279-4a52d1efe18d"
    $isMuRegistered = $false
    try {
        $svcMgr = New-Object -ComObject Microsoft.Update.ServiceManager
        $svcMgr.ClientApplicationID = "WIS Servis Toolkit"
        foreach ($svc in $svcMgr.Services) {
            if ($svc.ServiceID -eq $muServiceId) { $isMuRegistered = $true; break }
        }
        if (-not $isMuRegistered) {
            $svcMgr.AddService2($muServiceId, 7, "") | Out-Null
            $isMuRegistered = $true
        }
    } catch { $isMuRegistered = $false }

    # 2. Pretraga WUA kataloga unutar asinhronog Start-Job sa 120s watchdog timeout-om (IMP-16)
    # IMP-119b: Kada je Device Manager cist, trazi ISKLJUCIVO Type='Software' (bez Type='Driver')
    $dmCleanP6 = $false
    try {
        if (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue) {
            $dmCheckP6 = Test-WisDeviceManagerClean
            if ($dmCheckP6 -and [bool]$dmCheckP6.Clean) {
                $dmCleanP6 = $true
            }
        } else {
            $errDevsP6 = @(Get-CimInstance Win32_PnPEntity -ErrorAction SilentlyContinue | Where-Object {
                $_.ConfigManagerErrorCode -and $_.ConfigManagerErrorCode -notin @(0, 14, 22, 45) -and
                $_.PNPClass -notin @('Printer', 'PrintQueue', 'SoftwareDevice') -and
                $_.DeviceID -notmatch '^(ROOT|SWD)\\'
            })
            $dmCleanP6 = ($errDevsP6.Count -eq 0)
        }
    } catch {
        $dmCleanP6 = $false
    }

    $wuSearchCriteria = if ($dmCleanP6) {
        "IsInstalled=0 and Type='Software'"
    } else {
        "IsInstalled=0 and IsHidden=0"
    }
    if ($dmCleanP6 -and (Get-Command Write-ServisLog -ErrorAction SilentlyContinue)) {
        Write-ServisLog "[IMP-119b] Invoke-WindowsUpdateSecondPass: Device Manager je cist — pretrazujem iskljucivo softverske zakrpe ($wuSearchCriteria), bez Type='Driver'." -Level "INFO" -Component "Update"
    }

    $UpdateSession = $null
    $UpdatesToInstall = $null
    $searchTimeoutSec = 120
    $rawCount = 0
    $rawSearchItems = @()
    $searchErr = ""
    $searchTimedOut = $false
    $searchSkipped = $false

    $searchJob = $null
    try {
        $searchJob = Start-Job -ScriptBlock {
            param([string]$muSvcId, [bool]$isMuReg, [string]$searchCriteria)
            $out = [ordered]@{
                RawCount = 0
                Items    = @()
                Error    = ""
            }
            try {
                $effCriteria = if (-not [string]::IsNullOrWhiteSpace($searchCriteria)) { $searchCriteria } else { "IsInstalled=0 and IsHidden=0" }
                $sess = New-Object -ComObject Microsoft.Update.Session
                $searcher = $sess.CreateUpdateSearcher()
                $searcher.Online = $true
                $sr = $null
                try {
                    if ($isMuReg) {
                        $searcher.ServerSelection = 3
                        $searcher.ServiceID = $muSvcId
                    } else {
                        $searcher.ServerSelection = 2
                    }
                    $sr = $searcher.Search($effCriteria)
                } catch {
                    try {
                        $searcher.ServerSelection = 2
                        $sr = $searcher.Search($effCriteria)
                    } catch {
                        $searcher.ServerSelection = 0
                        $sr = $searcher.Search($effCriteria)
                    }
                }
                if ($sr -and $sr.Updates) {
                    $out.RawCount = [int]$sr.Updates.Count
                    $itemsList = @()
                    for ($idx = 0; $idx -lt $sr.Updates.Count; $idx++) {
                        $u = $sr.Updates.Item($idx)
                        $cats = @()
                        if ($u.Categories) {
                            foreach ($c in $u.Categories) {
                                $cats += [ordered]@{
                                    Name = [string]$c.Name
                                    Type = [string]$c.Type
                                }
                            }
                        }
                        $uDrvClass = ""
                        try { if ($u.DriverClass) { $uDrvClass = [string]$u.DriverClass } } catch {}
                        $uDesc = ""
                        try { if ($u.Description) { $uDesc = [string]$u.Description } } catch {}
                        $itemsList += [ordered]@{
                            Title       = [string]$u.Title
                            Description = $uDesc
                            DriverClass = $uDrvClass
                            Type        = [int]$u.Type
                            Categories  = @($cats)
                        }
                    }
                    $out.Items = @($itemsList)
                }
            } catch {
                $out.Error = $_.Exception.Message
            }
            return ($out | ConvertTo-Json -Depth 5 -Compress)
        } -ArgumentList $muServiceId, $isMuRegistered, $wuSearchCriteria
    } catch {
        $searchErr = $_.Exception.Message
    }

    if ($searchJob) {
        $swSearch = [System.Diagnostics.Stopwatch]::StartNew()
        while ($searchJob.State -eq 'Running') {
            $sElapsed = [int]$swSearch.Elapsed.TotalSeconds
            if ($sElapsed -ge $searchTimeoutSec) {
                $searchTimedOut = $true
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-WindowsUpdateSecondPass: Pretraga WUA kataloga prekoracila timeout (${searchTimeoutSec}s) - prekidam asinhrono i nastavljam zavrsetak." -Level "WARN" -Component "Update"
                }
                try {
                    $cleanupSearchPs = [powershell]::Create()
                    $null = $cleanupSearchPs.AddScript({
                        param($j)
                        try {
                            Stop-Job $j -ErrorAction SilentlyContinue
                            Remove-Job $j -Force -ErrorAction SilentlyContinue
                        } catch {}
                    }).AddArgument($searchJob)
                    $null = $cleanupSearchPs.BeginInvoke()
                } catch {}
                break
            }
            if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
                $searchSkipped = $true
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-WindowsUpdateSecondPass: Operater zatrazio preskakanje WUA pretrage drugog prolaza." -Level "WARN" -Component "Update"
                }
                try {
                    $cleanupSearchSkipPs = [powershell]::Create()
                    $null = $cleanupSearchSkipPs.AddScript({
                        param($j)
                        try {
                            Stop-Job $j -ErrorAction SilentlyContinue
                            Remove-Job $j -Force -ErrorAction SilentlyContinue
                        } catch {}
                    }).AddArgument($searchJob)
                    $null = $cleanupSearchSkipPs.BeginInvoke()
                } catch {}
                break
            }
            if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                Send-IpcProgress -Progress 9 -Phase 6 -PhaseName "Zavrsetak" -SubPhase "Pretraga WU (${sElapsed}s/${searchTimeoutSec}s)" -StatusMessage "Skeniranje zaostalih Windows Update zakrpi (${sElapsed}s)..."
            }
            Start-Sleep -Seconds 2
        }

        if (-not $searchTimedOut -and -not $searchSkipped -and $searchJob.State -eq 'Completed') {
            try {
                $searchJsonOut = Receive-Job $searchJob -ErrorAction SilentlyContinue | Select-Object -Last 1
                Remove-Job $searchJob -Force -ErrorAction SilentlyContinue
                if (-not [string]::IsNullOrWhiteSpace("$searchJsonOut")) {
                    $parsedSearch = ConvertFrom-Json -InputObject "$searchJsonOut" -ErrorAction SilentlyContinue
                    if ($parsedSearch) {
                        $rawCount = if ($null -ne $parsedSearch.RawCount) { [int]$parsedSearch.RawCount } else { 0 }
                        $rawSearchItems = @($parsedSearch.Items | Where-Object { $null -ne $_ })
                        if ($parsedSearch.Error) { $searchErr = [string]$parsedSearch.Error }
                    }
                }
            } catch {
                $searchErr = $_.Exception.Message
            }
        }
    }

    if ($searchTimedOut -or $searchSkipped) {
        $stopStatusMsg = if ($searchTimedOut) {
            "Pretraga drugog prolaza prekoracila zastitni timeout (${searchTimeoutSec}s) - nastavljam."
        } else {
            "Pretraga drugog prolaza preskocena na zahtev operatera."
        }
        Write-BackgroundWuStatus -Status $(if ($searchTimedOut) { "WARN" } else { "COMPLETED" }) -PhaseText "Windows Update: Pretraga prekinuta ($bgPreInstalled instalirano)" -FoundCount $bgPreFound -DownloadedCount $bgPreFound -InstalledCount $bgPreInstalled -RebootRequired $bgPreReboot
        try { Set-Content -Path "C:\setup\wu-secondpass-done.flag" -Value $(if ($searchTimedOut) { "SEARCH_TIMEOUT" } else { "SKIPPED" }) -Encoding ASCII -Force -ErrorAction SilentlyContinue } catch {}
        return @{
            Success        = $true
            InstalledCount = $bgPreInstalled
            RebootRequired = $bgPreReboot
            Message        = $stopStatusMsg
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($searchErr) -and $rawCount -eq 0) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-WindowsUpdateSecondPass: Greska pri pretrazi kataloga: $searchErr" -Level "WARN" -Component "Update"
        }
        try { Set-Content -Path "C:\setup\wu-secondpass-done.flag" -Value "SEARCH_ERROR" -Encoding ASCII -Force -ErrorAction SilentlyContinue } catch {}
        return @{
            Success        = $false
            InstalledCount = $bgPreInstalled
            RebootRequired = $bgPreReboot
            Message        = "Greska pri pretrazi: $searchErr"
        }
    }

    if ($rawCount -eq 0 -or $rawSearchItems.Count -eq 0) {
        $cleanMsg = "Sistem je u potpunosti azuriran (0 zaostalih zakrpi)."
        $totInst = $bgPreInstalled
        Write-BackgroundWuStatus -Status "COMPLETED" -PhaseText "Windows Update: Sistem azuran ($totInst instalirano)" -FoundCount $bgPreFound -DownloadedCount $bgPreFound -InstalledCount $totInst -RebootRequired $bgPreReboot
        try { Set-Content -Path "C:\setup\wu-secondpass-done.flag" -Value "DONE" -Encoding ASCII -Force -ErrorAction SilentlyContinue } catch {}
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-WindowsUpdateSecondPass: $cleanMsg" -Level "SUCCESS" -Component "Update"
        }
        if (Get-Command Send-IpcLog -ErrorAction SilentlyContinue) {
            Send-IpcLog -Message $cleanMsg -Level "SUCCESS" -Tag "[UPDATE]" -Phase 6
        }
        return @{
            Success        = $true
            InstalledCount = $totInst
            RebootRequired = $bgPreReboot
            Message        = $cleanMsg
        }
    }

    # Filtriranje prema konfiguraciji (DriversOnly, SkipCumulative, Full)
    $wuMode = Get-WUConfigMode
    if ($wuMode -ne "DriversOnly" -and -not (Test-Path "C:\setup\nas-prepatch-done.flag" -ErrorAction SilentlyContinue)) {
        try { Invoke-NasUpdatePrePatch -SkipDriverPreInstall } catch {}
    }

    $updateTitles = @()
    foreach ($u in $rawSearchItems) {
        # IMP-134 (Opcija A): Stroga blokada WUA Firmware/BIOS/UEFI/TPM/ME stavki u P6 drugom prolazu
        if (Test-WisWuaFirmwareUpdate -UpdateItem $u) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[FIRMWARE_BLOCK] [IMP-134] Invoke-WindowsUpdateSecondPass: Blokirana WUA Firmware stavka: $($u.Title)" -Level "WARN" -Component "Update"
            }
            continue
        }
        $isDrv = Test-IsDriverUpdate -UpdateItem $u
        $isCum = Test-IsCumulativeUpdate -UpdateItem $u

        if ($dmCleanP6 -and ($u.Type -eq 2 -or $isDrv)) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "[IMP-119b] Invoke-WindowsUpdateSecondPass: Preskacem WUA drajver '$($u.Title)' jer je Device Manager cist." -Level "DEBUG" -Component "Update"
            }
            continue
        }

        $includeItem = $false
        if ($wuMode -eq "DriversOnly") {
            if ($isDrv -and (-not $isCum)) { $includeItem = $true }
        } elseif ($wuMode -eq "SkipCumulative") {
            if (-not $isCum) { $includeItem = $true }
        } else {
            $includeItem = $true
        }

        if (-not $includeItem) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "  [PRESKOCENO - $wuMode] $($u.Title)" -Level "DEBUG" -Component "Update"
            }
            continue
        }

        $updateTitles += [string]$u.Title
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "  [ZAOSTALA ZAKRPA] $($u.Title)" -Level "INFO" -Component "Update"
        }
    }

    $count = $updateTitles.Count
    if ($count -eq 0) {
        $filteredCleanMsg = "Nakon primene filtera ($wuMode) nema preostalih zakrpa za drugi prolaz. Sistem je spreman za zavrsetak."
        Write-BackgroundWuStatus -Status "COMPLETED" -PhaseText "Windows Update: Zavrseno ($bgPreInstalled instalirano)" -FoundCount $bgPreFound -DownloadedCount $bgPreFound -InstalledCount $bgPreInstalled -RebootRequired $bgPreReboot
        try { Set-Content -Path "C:\setup\wu-secondpass-done.flag" -Value "DONE" -Encoding ASCII -Force -ErrorAction SilentlyContinue } catch {}
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-WindowsUpdateSecondPass: $filteredCleanMsg" -Level "SUCCESS" -Component "Update"
        }
        if (Get-Command Send-IpcLog -ErrorAction SilentlyContinue) {
            Send-IpcLog -Message $filteredCleanMsg -Level "SUCCESS" -Tag "[UPDATE]" -Phase 6
        }
        return @{
            Success        = $true
            InstalledCount = $bgPreInstalled
            RebootRequired = $bgPreReboot
            Message        = $filteredCleanMsg
        }
    }

    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "Invoke-WindowsUpdateSecondPass: Detektovano $count zaostalih azuriranja (Rezim: $wuMode). Zapocinjem preuzimanje i instalaciju (Zaštitni Timeout: ${TimeoutSeconds}s)..." -Level "INFO" -Component "Update"
    }
    Write-BackgroundWuStatus -Status "INSTALLING" -PhaseText "Zavrsni WU: Instalacija $count azuriranja..." -FoundCount ($bgPreFound + $count) -DownloadedCount $bgPreFound -InstalledCount $bgPreInstalled -RebootRequired $bgPreReboot

    # 3. Kontrolisano preuzimanje i instalacija zaostalih zakrpi uz zaštitni timeout
    $rebootReq = $bgPreReboot
    $installedOk = 0
    $hasPassWarnings = $false
    $timedOut = $false
    $swPass = [System.Diagnostics.Stopwatch]::StartNew()

    $titlesJson = ConvertTo-Json -InputObject @($updateTitles) -Compress
    $job = $null
    try {
        $job = Start-Job -ScriptBlock {
            param([string]$titlesJson, [string]$muSvcId, [bool]$useMu, [string]$searchCriteria)
            try {
                $titles = @()
                if (-not [string]::IsNullOrWhiteSpace($titlesJson)) {
                    try {
                        $parsedTitles = ConvertFrom-Json -InputObject $titlesJson
                        if ($null -ne $parsedTitles) {
                            $titles = @($parsedTitles)
                        }
                    } catch {
                        $titles = @()
                    }
                }
                $effCriteria = if (-not [string]::IsNullOrWhiteSpace($searchCriteria)) { $searchCriteria } else { "IsInstalled=0 and IsHidden=0" }
                $session = New-Object -ComObject Microsoft.Update.Session
                $searcher = $session.CreateUpdateSearcher()
                $searcher.Online = $true
                if ($useMu -and $muSvcId) {
                    $searcher.ServerSelection = 3
                    $searcher.ServiceID = $muSvcId
                } else {
                    $searcher.ServerSelection = 2
                }
                try {
                    $res = $searcher.Search($effCriteria)
                } catch {
                    $searcher.ServerSelection = 0
                    $res = $searcher.Search($effCriteria)
                }
                if (-not $res -or -not $res.Updates -or $res.Updates.Count -eq 0) {
                    return @{ Success = $true; Installed = 0; FailedCount = 0; Reboot = $false }
                }
                $fwJobRx = '(?i)(?:\b(?:System Firmware|BIOS|UEFI|TPM Firmware|ME Firmware|Firmware Update)\b|SurfaceUEFI|SurfaceSAM|SurfaceME|SurfaceTouchPadProcessorUpdate|SurfaceCFUOverHid|SurfaceStorageFwUpdate|FwUpdate)'
                $coll = New-Object -ComObject Microsoft.Update.UpdateColl
                for ($j = 0; $j -lt $res.Updates.Count; $j++) {
                    $upItem = $res.Updates.Item($j)
                    $upCls = ""
                    try { if ($upItem.DriverClass) { $upCls = ([string]$upItem.DriverClass).Trim() } } catch {}
                    $upTitle = try { [string]$upItem.Title } catch { "" }
                    $upDesc = ""
                    try { if ($upItem.Description) { $upDesc = [string]$upItem.Description } } catch {}
                    if (($upCls -ieq "Firmware") -or ($upTitle -match $fwJobRx) -or ($upDesc -match $fwJobRx)) {
                        continue
                    }
                    if ($titles -and ($titles -contains $upItem.Title)) {
                        if (-not $upItem.EulaAccepted) { try { $upItem.AcceptEula() } catch {} }
                        $coll.Add($upItem) | Out-Null
                    }
                }
                if ($coll.Count -eq 0) {
                    return @{ Success = $true; Installed = 0; FailedCount = 0; Reboot = $false }
                }
                $dl = $session.CreateUpdateDownloader()
                $dl.Updates = $coll
                $dl.Download() | Out-Null

                $inst = $session.CreateUpdateInstaller()
                $inst.Updates = $coll
                $inst.ForceQuiet = $true
                $instRes = $inst.Install()

                $jobInstalledOk = 0
                $jobFailedCount = 0
                $jobFailedItems = @()
                for ($k = 0; $k -lt $coll.Count; $k++) {
                    $itemTitle = try { [string]($coll.Item($k).Title) } catch { "Update #$($k + 1)" }
                    $itemRc = -1
                    $itemHRes = ""
                    try {
                        if ($instRes) {
                            $itemResObj = $instRes.GetUpdateResult($k)
                            if ($itemResObj) {
                                $itemRc = [int]$itemResObj.ResultCode
                                try { $itemHRes = ("0x{0:X8}" -f $itemResObj.HResult) } catch {}
                            }
                        }
                    } catch {
                        $itemRc = if ($instRes) { [int]$instRes.ResultCode } else { -1 }
                    }
                    if ($itemRc -in @(2, 3)) {
                        $jobInstalledOk++
                    } else {
                        $jobFailedCount++
                        $jobFailedItems += [PSCustomObject]@{
                            Title      = $itemTitle
                            ResultCode = $itemRc
                            HResult    = if ($itemHRes) { $itemHRes } else { "N/A" }
                        }
                    }
                }
                if ($jobInstalledOk -eq 0 -and $jobFailedCount -eq 0 -and $instRes -and $instRes.ResultCode -in @(2, 3)) {
                    $jobInstalledOk = $coll.Count
                }

                return @{
                    Success     = $true
                    Installed   = $jobInstalledOk
                    FailedCount = $jobFailedCount
                    FailedItems = $jobFailedItems
                    TotalCount  = $coll.Count
                    Reboot      = [bool]($instRes -and $instRes.RebootRequired)
                    Code        = if ($instRes) { $instRes.ResultCode } else { 0 }
                }
            } catch {
                return @{
                    Success     = $false
                    Installed   = 0
                    FailedCount = 0
                    Error       = $_.Exception.Message
                }
            }
        } -ArgumentList $titlesJson, $muServiceId, $isMuRegistered, $wuSearchCriteria
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Upozorenje: Nije moguće pokrenuti Start-Job za WU drugi prolaz ($($_.Exception.Message)), prelazim na direktno izvršavanje." -Level "WARN" -Component "Update"
        }
    }

    if ($job) {
        # Kontrolisano praćenje posla sa zaštitnim timeout-om
        while ($job.State -eq 'Running') {
            $elapsedSec = [int]$swPass.Elapsed.TotalSeconds
            if ($elapsedSec -ge $TimeoutSeconds) {
                $timedOut = $true
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-WindowsUpdateSecondPass: Zaštitni timeout (${TimeoutSeconds}s) dostignut tokom obrade zaostalih zakrpi! Prekidam posao bez blokiranja servisa." -Level "WARN" -Component "Update"
                }
                try {
                    $cleanupPs = [powershell]::Create()
                    $null = $cleanupPs.AddScript({
                        param($j)
                        try {
                            Stop-Job $j -ErrorAction SilentlyContinue
                            Remove-Job $j -Force -ErrorAction SilentlyContinue
                        } catch {}
                    }).AddArgument($job)
                    $null = $cleanupPs.BeginInvoke()
                } catch {}
                break
            }

            # Provera zahteva operatera za preskakanjem
            if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Invoke-WindowsUpdateSecondPass: Operater je zatražio preskakanje drugog prolaza." -Level "WARN" -Component "Update"
                }
                try {
                    $cleanupSkipPs = [powershell]::Create()
                    $null = $cleanupSkipPs.AddScript({
                        param($j)
                        try {
                            Stop-Job $j -ErrorAction SilentlyContinue
                            Remove-Job $j -Force -ErrorAction SilentlyContinue
                        } catch {}
                    }).AddArgument($job)
                    $null = $cleanupSkipPs.BeginInvoke()
                } catch {}
                break
            }

            if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                Send-IpcProgress -Progress 9 -Phase 6 -PhaseName "Završetak" -SubPhase "Dual-Pass Update (${elapsedSec}s/${TimeoutSeconds}s)" -StatusMessage "Preuzimanje i instalacija $count Windows Update zakrpi (${elapsedSec}s)..."
            }
            Start-Sleep -Seconds 2
        }

        if (-not $timedOut -and $job.State -eq 'Completed') {
            try {
                $jobResult = Receive-Job $job -ErrorAction SilentlyContinue
                Remove-Job $job -Force -ErrorAction SilentlyContinue
                if ($jobResult -and $jobResult.Success) {
                    $installedOk = [int]$jobResult.Installed
                    if ($jobResult.Reboot) { $rebootReq = $true }
                    $jobResCode = if ($null -ne $jobResult.Code) { [int]$jobResult.Code } else { 0 }
                    if (($jobResult.FailedCount -and [int]$jobResult.FailedCount -gt 0) -or ($jobResCode -ge 4)) {
                        $hasPassWarnings = $true
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Invoke-WindowsUpdateSecondPass: Instalirano $installedOk/$($jobResult.TotalCount) zakrpi u drugom prolazu, neuspelih: $($jobResult.FailedCount) (ResultCode: $jobResCode)." -Level "WARN" -Component "Update"
                            if ($jobResult.PSObject.Properties['FailedItems'] -and $jobResult.FailedItems) {
                                foreach ($fi in @($jobResult.FailedItems)) {
                                    Write-ServisLog "Invoke-WindowsUpdateSecondPass [NEUSPELA ZAKRPA]: '$($fi.Title)' (ResultCode: $($fi.ResultCode), HResult: $($fi.HResult))." -Level "WARN" -Component "Update"
                                }
                            }
                        }
                    }
                } elseif ($jobResult -and $jobResult.Error) {
                    $hasPassWarnings = $true
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "Invoke-WindowsUpdateSecondPass: Upozorenje iz posla zaostalih zakrpi: $($jobResult.Error)" -Level "WARN" -Component "Update"
                    }
                }
            } catch {}
        }
    } elseif ($UpdateSession -and $UpdatesToInstall) {
        # Fallback na direktno izvršavanje
        try {
            $Downloader = $UpdateSession.CreateUpdateDownloader()
            $Downloader.Updates = $UpdatesToInstall
            $Downloader.Download() | Out-Null

            $Installer = $UpdateSession.CreateUpdateInstaller()
            $Installer.Updates = $UpdatesToInstall
            $Installer.ForceQuiet = $true
            $InstallResult = $Installer.Install()

            if ($InstallResult) {
                if ($InstallResult.RebootRequired) { $rebootReq = $true }
                $resCode = [int]$InstallResult.ResultCode
                $dirOk = 0
                $dirFail = 0
                for ($k = 0; $k -lt $UpdatesToInstall.Count; $k++) {
                    $uTitle = try { [string]($UpdatesToInstall.Item($k).Title) } catch { "Update #$($k + 1)" }
                    $uRc = $resCode
                    $uHRes = "N/A"
                    try {
                        $uResObj = $InstallResult.GetUpdateResult($k)
                        if ($uResObj) {
                            $uRc = [int]$uResObj.ResultCode
                            try { $uHRes = ("0x{0:X8}" -f $uResObj.HResult) } catch {}
                        }
                    } catch {}
                    if ($uRc -in @(2, 3)) {
                        $dirOk++
                    } else {
                        $dirFail++
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "Invoke-WindowsUpdateSecondPass [NEUSPELA ZAKRPA]: '$uTitle' (ResultCode: $uRc, HResult: $uHRes)." -Level "WARN" -Component "Update"
                        }
                    }
                }
                $installedOk = $dirOk
                if ($resCode -ge 4 -or $dirFail -gt 0) { $hasPassWarnings = $true }
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    $logLvl = if ($resCode -ge 4 -or $dirFail -gt 0) { "WARN" } else { "SUCCESS" }
                    Write-ServisLog "Invoke-WindowsUpdateSecondPass: Instalacija zavrsena (ResultCode: $resCode, Instalirano: $dirOk/$($UpdatesToInstall.Count), Neuspelih: $dirFail, RebootRequired: $rebootReq)." -Level $logLvl -Component "Update"
                }
            }
        } catch {
            $hasPassWarnings = $true
            $instErr = $_.Exception.Message
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-WindowsUpdateSecondPass: Greska pri instalaciji zaostalih zakrpi: $instErr" -Level "WARN" -Component "Update"
            }
        }
    }

    if ($UpdatesToInstall -and ($installedOk -gt 0 -or (-not $timedOut -and $count -gt 0))) {
        try {
            Export-ServisWindowsUpdates -Updates $UpdatesToInstall
        } catch {}
    }

    $totalInstalledFinal = $bgPreInstalled + $installedOk
    $totalFoundFinal = $bgPreFound + $count
    Write-BackgroundWuStatus -Status $(if ($timedOut -or $hasPassWarnings) { "WARN" } else { "COMPLETED" }) -PhaseText "Windows Update: Zavrseno ($totalInstalledFinal/$totalFoundFinal instalirano)" -FoundCount $totalFoundFinal -DownloadedCount $totalFoundFinal -InstalledCount $totalInstalledFinal -RebootRequired $rebootReq
    try { Set-Content -Path "C:\setup\wu-secondpass-done.flag" -Value "DONE" -Encoding ASCII -Force -ErrorAction SilentlyContinue } catch {}

    $finalMsg = if ($timedOut) {
        "Drugi prolaz Windows Update-a prekinut (dostignut zaštitni timeout ${TimeoutSeconds}s), servis nastavlja dalje bez zastoja."
    } else {
        "Drugi prolaz Windows Update-a zavrsen. Obradjeno zakrpi: $count (Instalirano: $installedOk, Ukupno: $totalInstalledFinal, RebootRequired: $rebootReq)."
    }
    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "Invoke-WindowsUpdateSecondPass: $finalMsg" -Level $(if ($timedOut -or $hasPassWarnings) { 'WARN' } else { 'SUCCESS' }) -Component "Update"
    }

    return @{
        Success        = $true
        InstalledCount = $totalInstalledFinal
        RebootRequired = $rebootReq
        Message        = $finalMsg
    }
}

function Wait-WindowsUpdateCompletionBarrier {
    [CmdletBinding()]
    param(
        [int]$TimeoutSeconds = 60,
        [int]$PollIntervalSeconds = 4,
        [switch]$Force
    )

    # Ako je drugi prolaz u Fazi 6 vec kompletirao proveru i nas pozadinski WU radnik nije aktivan,
    # ne cekamo Windowsove idle servise (MoUsoCoreWorker / TrustedInstaller / TiWorker ostaju u RAM-u na Win11 24H2)
    $bgStatusFile = "C:\setup\wu-bg-status.json"
    $spDoneFile = "C:\setup\wu-secondpass-done.flag"
    if ((-not $Force) -and (Test-Path $spDoneFile)) {
        $bgStillActive = $false
        $bgStateLabel = "DONE"
        if (Test-Path $bgStatusFile) {
            try {
                $rawBg = Get-Content -Path $bgStatusFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
                if ($rawBg) {
                    $bgObj = ConvertFrom-Json -InputObject $rawBg -ErrorAction SilentlyContinue
                    if ($bgObj) {
                        $bgSt = "$($bgObj.status)".ToUpperInvariant()
                        $bgStateLabel = $bgSt
                        if ($bgSt -in @("STARTING", "SEARCHING", "DOWNLOADING", "INSTALLING", "HARVESTING", "RUNNING")) {
                            $bgPid = if ($null -ne $bgObj.pid) { [int]$bgObj.pid } else { 0 }
                            if ($bgPid -gt 0 -and (Get-Process -Id $bgPid -ErrorAction SilentlyContinue)) {
                                $bgStillActive = $true
                            }
                        }
                    }
                }
            } catch {}
        }

        if (-not $bgStillActive) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Wait-WindowsUpdateCompletionBarrier: Zavrsni Windows Update (wu-secondpass-done.flag) i pozadinski radnik su kompletirani ($bgStateLabel). Preskacem dodatno cekanje." -Level "SUCCESS" -Component "Update"
            }
            return @{
                Success       = $true
                WaitedSeconds = 0
                TimedOut      = $false
                Skipped       = $false
            }
        }
    }

    $wuMode = Get-WUConfigMode
    if (-not $Force) {
        if ($wuMode -eq "DriversOnly" -and $TimeoutSeconds -gt 30) {
            $TimeoutSeconds = 30
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Wait-WindowsUpdateCompletionBarrier: Rezim rada je DriversOnly - skracujem maksimalno cekanje na pozadinske WU procese na 30s kako servis ne bi cekao preuzimanje OS LCU paketa." -Level "INFO" -Component "Update"
            }
        } elseif ($TimeoutSeconds -gt 60) {
            $TimeoutSeconds = 60
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Wait-WindowsUpdateCompletionBarrier: Ogranicavam maksimalno cekanje na pozadinske WU procese na 60s." -Level "INFO" -Component "Update"
            }
        }
    }

    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
        Write-ServisLog "Wait-WindowsUpdateCompletionBarrier: Pokrenuta barijera za pracenje zavrsetka Windows Update-a (Timeout: ${TimeoutSeconds}s)..." -Level "STEP" -Component "Update"
    }
    if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
        Send-IpcProgress -Progress 10 -Phase 6 -PhaseName "Završetak" -SubPhase "WU Barijera" -StatusMessage "Provera pozadinskih procesa Windows Update-a..."
    }

    $startTime = [datetime]::UtcNow
    $lastLogTime = [datetime]::MinValue
    $consecutiveIdleCount = 0
    $requiredIdleChecks = 2
    $timedOut = $false
    $skipped = $false

    # Pratimo iskljucivo stvarne instalaterske servise (ne idle MoUsoCoreWorker / UsoClient orkestrator na Win11 24H2)
    $wuProcesses = @("tiworker", "trustedinstaller")
    $prevCpuByPid = @{}

    while ($true) {
        # 1. Provera da li je operater u GUI-ju kliknuo Preskoci / Skip
        if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
            $skipped = $true
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Wait-WindowsUpdateCompletionBarrier: Operater je zatrazio preskakanje Windows Update barijere." -Level "WARN" -Component "Update"
            }
            break
        }

        # 2. Timeout provera
        $elapsedSec = [int]([datetime]::UtcNow - $startTime).TotalSeconds
        if ($elapsedSec -ge $TimeoutSeconds) {
            $timedOut = $true
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Wait-WindowsUpdateCompletionBarrier: Istekao timeout (${TimeoutSeconds}s). Prekidam cekanje radi zavrsetka procesa." -Level "WARN" -Component "Update"
            }
            break
        }

        # 3. Detekcija aktivnih instalaterskih procesa (samo ako zaista trose CPU, ne idle cekanje SCM-a)
        $activeWuProcs = @()
        $currentSeenPids = @{}
        foreach ($procName in $wuProcesses) {
            $procs = Get-Process -Name $procName -ErrorAction SilentlyContinue
            if ($procs) {
                foreach ($p in $procs) {
                    $pidKey = [int]$p.Id
                    $currentSeenPids[$pidKey] = $true
                    $cpuMs = -1.0
                    try { $cpuMs = [double]$p.TotalProcessorTime.TotalMilliseconds } catch { $cpuMs = -1.0 }

                    $isCpuActive = $false
                    if ($cpuMs -lt 0) {
                        $isCpuActive = $true
                    } elseif (-not $prevCpuByPid.ContainsKey($pidKey)) {
                        $prevCpuByPid[$pidKey] = $cpuMs
                        # Na prvom uzorku ostavljamo jedno ocitavanje da naredni prolaz izmeri CPU deltu
                        $isCpuActive = $true
                    } else {
                        $deltaMs = $cpuMs - [double]$prevCpuByPid[$pidKey]
                        $prevCpuByPid[$pidKey] = $cpuMs
                        if ($deltaMs -ge 150.0) {
                            $isCpuActive = $true
                        }
                    }

                    if ($isCpuActive) {
                        $activeWuProcs += "$($p.ProcessName) (PID: $($p.Id))"
                    }
                }
            }
        }
        foreach ($oldPid in @($prevCpuByPid.Keys)) {
            if (-not $currentSeenPids.ContainsKey($oldPid)) {
                $prevCpuByPid.Remove($oldPid)
            }
        }

        # 4. Detekcija aktivnih BITS transfer poslova za Windows Update
        $activeBitsCount = 0
        try {
            $bitsJobs = Get-BitsTransfer -AllUsers -ErrorAction SilentlyContinue
            if ($bitsJobs) {
                $wuBits = $bitsJobs | Where-Object {
                    $_.JobState -in @('Connecting', 'Transferring', 'Transferred') -and
                    ($_.DisplayName -match '(?i)Update|WU|USO|SoftwareDistribution' -or $_.FilesTotal -gt 0)
                }
                if ($wuBits) {
                    $activeBitsCount = @($wuBits).Count
                }
            }
        } catch {}

        # 5. Provera stanja zauzetosti
        $isBusy = ($activeWuProcs.Count -gt 0) -or ($activeBitsCount -gt 0)

        if ($isBusy) {
            $consecutiveIdleCount = 0
            $now = [datetime]::UtcNow
            if (($now - $lastLogTime).TotalSeconds -ge 12) {
                $lastLogTime = $now
                $busyDetails = @()
                if ($activeWuProcs.Count -gt 0) { $busyDetails += "Procesi: " + ($activeWuProcs -join ", ") }
                if ($activeBitsCount -gt 0) { $busyDetails += "BITS poslova: $activeBitsCount" }
                $statusDetail = $busyDetails -join " | "
                $remainSec = $TimeoutSeconds - $elapsedSec

                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Wait-WindowsUpdateCompletionBarrier: Windows Update aktivan u pozadini ($statusDetail). Cekam... (Preostalo do timeout-a: ${remainSec}s)" -Level "INFO" -Component "Update"
                }
                if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                    Send-IpcProgress -Progress 12 -Phase 6 -PhaseName "Završetak" -SubPhase "WU Barijera" -StatusMessage "Windows Update skida/instalira zakrpe u pozadini (${remainSec}s)..."
                }
            }
        } else {
            $consecutiveIdleCount++
            if ($consecutiveIdleCount -ge $requiredIdleChecks) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "Wait-WindowsUpdateCompletionBarrier: Svi pozadinski procesi i transferi Windows Update-a su zavrseni (${elapsedSec}s)." -Level "SUCCESS" -Component "Update"
                }
                break
            }
        }

        Start-Sleep -Seconds $PollIntervalSeconds
    }

    $totalWait = [int]([datetime]::UtcNow - $startTime).TotalSeconds
    return @{
        Success       = (-not $timedOut)
        WaitedSeconds = $totalWait
        TimedOut      = $timedOut
        Skipped       = $skipped
    }
}

function Write-DriverStageStatus {
    [CmdletBinding()]
    param(
        [ValidateSet("IDLE", "SEARCHING", "DOWNLOADING", "READY_TO_INSTALL", "NONE_NEEDED", "INSTALLING", "DONE", "FAILED")]
        [string]$State = "IDLE",
        [int]$HubStagedCount = 0,
        [int]$WuDownloadedCount = 0,
        [int]$TotalCount = 0,
        [string]$CurrentItem = "",
        [string]$LocalSetupDir = "C:\setup",
        [int]$WorkerPid = 0
    )
    try {
        if (-not (Test-Path $LocalSetupDir)) {
            New-Item -Path $LocalSetupDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
        }
        $effPid = if ($WorkerPid -gt 0) {
            $WorkerPid
        } elseif ($State -in @("SEARCHING", "DOWNLOADING", "INSTALLING")) {
            [int]$PID
        } else {
            0
        }
        $statusFile = Join-Path $LocalSetupDir "driver-stage-status.json"
        $tempFile = Join-Path $LocalSetupDir "driver-stage-status.tmp"
        $payload = [ordered]@{
            state               = $State
            worker_pid          = $effPid
            hub_staged_count    = [int]([Math]::Max(0, $HubStagedCount))
            wu_downloaded_count = [int]([Math]::Max(0, $WuDownloadedCount))
            total_count         = [int]([Math]::Max(0, $TotalCount))
            current_item        = [string]$CurrentItem
            updated_at_utc      = [datetime]::UtcNow.ToString("o")
        }
        $json = $payload | ConvertTo-Json -Depth 4 -Compress
        [System.IO.File]::WriteAllText($tempFile, $json, [System.Text.Encoding]::UTF8)
        Move-Item -Path $tempFile -Destination $statusFile -Force -ErrorAction SilentlyContinue
    } catch {}
}

function Get-WisProblematicDevicesForStaging {
    [CmdletBinding()]
    param()
    $collected = [System.Collections.Generic.List[object]]::new()
    $seenIds = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)

    $allPnp = @()
    try {
        $allPnp = @(Get-CimInstance Win32_PnPEntity -ErrorAction Stop)
    } catch {
        try {
            $allPnp = @(Get-WmiObject Win32_PnPEntity -ErrorAction SilentlyContinue)
        } catch {}
    }

    foreach ($d in ($allPnp | Where-Object {
        $_.ConfigManagerErrorCode -and
        $_.ConfigManagerErrorCode -notin @(0, 14, 22, 45) -and
        $_.HardwareID -and
        $_.PNPClass -notin @('Printer', 'PrintQueue', 'SoftwareDevice') -and
        $_.DeviceID -notmatch '^(ROOT|SWD)\\'
    })) {
        if ($d.DeviceID -and $seenIds.Add($d.DeviceID)) { $collected.Add($d) }
    }

    # PCI Microsoft Basic Display Adapter / Standard VGA
    $basicGpuIds = @()
    try {
        $basicGpuIds = @(Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | Where-Object {
            $_.Name -match '(?i)Microsoft Basic Display Adapter|Standard VGA' -and $_.PNPDeviceID -match '^PCI\\VEN_'
        } | Select-Object -ExpandProperty PNPDeviceID)
    } catch {}

    foreach ($d in ($allPnp | Where-Object {
        $_.HardwareID -and
        $_.DeviceID -match '^PCI\\VEN_' -and
        (
            ($_.Name -match '(?i)Microsoft Basic Display Adapter|Standard VGA') -or
            ($_.Description -match '(?i)Microsoft Basic Display Adapter|Standard VGA') -or
            ($basicGpuIds -contains $_.DeviceID)
        )
    })) {
        if ($d.DeviceID -and $seenIds.Add($d.DeviceID)) { $collected.Add($d) }
    }

    return @($collected)
}

function Get-WisStagedHubInfCoverage {
    [CmdletBinding()]
    param(
        [string]$StageDir = "C:\setup\DriverStage\Hub"
    )
    $coveredHwids = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $coveredBaseHwids = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $coveredClasses = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $infCount = 0

    if ($StageDir -and (Test-Path -LiteralPath $StageDir -PathType Container -ErrorAction SilentlyContinue)) {
        $infFiles = @(Get-ChildItem -LiteralPath $StageDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue)
        $infCount = $infFiles.Count
        $hwidRx = [regex]::new('(?i)\b((?:PCI|USB|ACPI|HDAUDIO|INTELAUDIO|HID|BTH|BTHLE|SD|DISPLAY)\\[A-Z0-9_&\-\{\}]+)')
        $classRx = [regex]::new('(?mi)^\s*Class\s*=\s*([^\r\n;#]+)')
        foreach ($inf in $infFiles) {
            try {
                $txt = [System.IO.File]::ReadAllText($inf.FullName)
                if ([string]::IsNullOrWhiteSpace($txt)) { continue }
                $cm = $classRx.Match($txt)
                if ($cm.Success) {
                    $cls = $cm.Groups[1].Value.Trim()
                    if (-not [string]::IsNullOrWhiteSpace($cls)) {
                        [void]$coveredClasses.Add($cls)
                    }
                }
                foreach ($hm in $hwidRx.Matches($txt)) {
                    $hw = $hm.Groups[1].Value.Trim().ToUpperInvariant()
                    if (-not [string]::IsNullOrWhiteSpace($hw)) {
                        [void]$coveredHwids.Add($hw)
                        $baseHw = $hw -replace '&REV_[0-9A-F]+', ''
                        [void]$coveredBaseHwids.Add($baseHw)
                    }
                }
            } catch {}
        }
    }

    return @{
        InfCount         = $infCount
        CoveredHwids     = $coveredHwids
        CoveredBaseHwids = $coveredBaseHwids
        CoveredClasses   = $coveredClasses
    }
}

function Test-WisDeviceCoveredByStagedHub {
    param(
        $Device,
        $Coverage
    )
    if (-not $Device -or -not $Coverage -or $Coverage.InfCount -le 0) { return $false }
    $hwList = @($Device.HardwareID | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
    foreach ($hw in $hwList) {
        $u = ([string]$hw).Trim().ToUpperInvariant()
        if ($Coverage.CoveredHwids.Contains($u)) { return $true }
        $uBase = $u -replace '&REV_[0-9A-F]+', ''
        if ($Coverage.CoveredBaseHwids.Contains($uBase)) { return $true }

        $devSubsys = ""
        if ($uBase -match '(&SUBSYS_[0-9A-F]{8})') {
            $devSubsys = $matches[1]
        }
        if ($uBase -match '^((?:PCI|USB)\\(?:VEN|VID)_[0-9A-F]{4}&(?:DEV|PID)_[0-9A-F]{4})') {
            $venDev = $matches[1]
            foreach ($cb in $Coverage.CoveredBaseHwids) {
                if (-not $cb.StartsWith($venDev, [System.StringComparison]::OrdinalIgnoreCase)) {
                    continue
                }
                # IMP-105: StartsWith($venDev) fallback dozvoljen SAMO kada zapis u .inf-u NEMA sopstveni SUBSYS_.
                # 4-delni SUBSYS zapis u .inf-u mora se tacno poklopiti sa SUBSYS-om uredjaja.
                if ($cb -match '(&SUBSYS_[0-9A-F]{8})') {
                    $infSubsys = $matches[1]
                    if (-not [string]::IsNullOrWhiteSpace($devSubsys) -and $infSubsys.Equals($devSubsys, [System.StringComparison]::OrdinalIgnoreCase)) {
                        return $true
                    }
                } else {
                    return $true
                }
            }
        }
    }
    return $false
}

function Test-WisWuaDriverCoveredByStagedHub {
    <#
    .SYNOPSIS
        IMP-105: Proverava da li su ciljni HWID-ovi WUA drajvera zaista pokriveni u DriverStage\Hub,
        bez grubog odbacivanja po celom DriverClass imenu.
    #>
    [CmdletBinding()]
    param(
        $UpdateItem,
        $Coverage
    )
    if (-not $UpdateItem -or -not $Coverage -or $Coverage.InfCount -le 0) { return $false }

    $targetHwids = [System.Collections.Generic.List[string]]::new()
    try {
        $drvHw = $null
        if ($UpdateItem.PSObject.Properties['DriverHardwareID']) {
            $drvHw = $UpdateItem.DriverHardwareID
        } else {
            try { $drvHw = $UpdateItem.DriverHardwareID } catch {}
        }
        if ($drvHw) {
            foreach ($h in @($drvHw)) {
                $hs = ([string]$h).Trim()
                if (-not [string]::IsNullOrWhiteSpace($hs) -and -not $targetHwids.Contains($hs)) {
                    [void]$targetHwids.Add($hs)
                }
            }
        }
    } catch {}

    if ($targetHwids.Count -eq 0) {
        try {
            $bundled = $null
            if ($UpdateItem.PSObject.Properties['BundledUpdates']) { $bundled = $UpdateItem.BundledUpdates }
            if ($bundled) {
                foreach ($bu in $bundled) {
                    if (-not $bu) { continue }
                    $bHw = $null
                    try { $bHw = $bu.DriverHardwareID } catch {}
                    if ($bHw) {
                        foreach ($h in @($bHw)) {
                            $hs = ([string]$h).Trim()
                            if (-not [string]::IsNullOrWhiteSpace($hs) -and -not $targetHwids.Contains($hs)) {
                                [void]$targetHwids.Add($hs)
                            }
                        }
                    }
                }
            }
        } catch {}
    }

    if ($targetHwids.Count -eq 0) {
        return $false
    }

    $pseudoDev = [PSCustomObject]@{ HardwareID = @($targetHwids) }
    return (Test-WisDeviceCoveredByStagedHub -Device $pseudoDev -Coverage $Coverage)
}

function Invoke-HubBatchDriverResolveAndStage {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [object[]]$Devices,
        [Parameter(Mandatory = $true)]
        [string]$HubUrl,
        [string]$ClientToken = "",
        [string]$StageDir = "C:\setup\DriverStage\Hub",
        [string]$LocalSetupDir = "C:\setup",
        [int]$PollBudgetSeconds = 480,
        [int]$PollIntervalSeconds = 10
    )

    $stagedCount = 0
    if (-not $Devices -or $Devices.Count -eq 0 -or [string]::IsNullOrWhiteSpace($HubUrl)) {
        return 0
    }
    if (-not (Test-Path $StageDir)) {
        New-Item -Path $StageDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
    }

    $sysMfg = ""
    $sysModel = ""
    $sysSku = ""
    $sysSerial = ""
    try {
        $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
        if ($cs) {
            if ($cs.Manufacturer) { $sysMfg = $cs.Manufacturer.Trim() }
            if ($cs.Model) { $sysModel = $cs.Model.Trim() }
            if ($cs.PSObject.Properties['SystemSKUNumber'] -and $cs.SystemSKUNumber) { $sysSku = $cs.SystemSKUNumber.Trim() }
        }
        $bios = Get-CimInstance Win32_BIOS -ErrorAction SilentlyContinue
        if ($bios -and $bios.SerialNumber) { $sysSerial = $bios.SerialNumber.Trim() }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "BatchDriverResolve: Upozorenje pri citanju sistemskih parametara: $($_.Exception.Message)" -Level "WARN" -Component "BgDriverDL"
        }
    }

    $devJsonItems = New-Object System.Collections.Generic.List[string]
    foreach ($dev in $Devices) {
        $dName = if ($dev.Name) { [string]$dev.Name } elseif ($dev.Description) { [string]$dev.Description } else { [string]$dev.DeviceID }
        $dHwids = @($dev.HardwareID | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
        if ($dHwids.Count -eq 0) { continue }
        $hwArrJson = "[" + ((@($dHwids | ForEach-Object { ConvertTo-Json -InputObject ([string]$_) -Compress })) -join ",") + "]"
        $dObj = [ordered]@{
            device_name = $dName
            device_id   = [string]$dev.DeviceID
            hwids       = "__WIS_DEV_HWIDS__"
        }
        $dJson = ($dObj | ConvertTo-Json -Compress).Replace('"__WIS_DEV_HWIDS__"', $hwArrJson)
        [void]$devJsonItems.Add($dJson)
    }

    if ($devJsonItems.Count -eq 0) { return 0 }
    $devicesArrayJson = "[" + ($devJsonItems -join ",") + "]"

    $reqObj = [ordered]@{
        manufacturer   = $sysMfg
        model          = $sysModel
        serial_number  = $sysSerial
        system_sku     = $sysSku
        async_download = $true
        devices        = "__WIS_DEVICES_ARR__"
    }
    $reqBody = ($reqObj | ConvertTo-Json -Compress).Replace('"__WIS_DEVICES_ARR__"', $devicesArrayJson)

    $resolveUrl = "$($HubUrl.TrimEnd('/'))/api/drivers/resolve"
    $headers = @{ "Content-Type" = "application/json; charset=utf-8" }
    if (-not [string]::IsNullOrWhiteSpace($ClientToken)) {
        $headers["X-ServisHub-Client-Token"] = $ClientToken
    }

    $downloadedUrls = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $pollSw = [System.Diagnostics.Stopwatch]::StartNew()
    $attempt = 0
    # IMP-111: Dozvoli do 3 uzastopne prolazne HTTP greske pre break-a, postujuci budzet i skip
    $consecutiveHttpErrors = 0
    $maxConsecutiveHttpErrors = 3

    while ($true) {
        if ($pollSw.Elapsed.TotalSeconds -ge $PollBudgetSeconds) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-HubBatchDriverResolveAndStage: Istekao budzet (${PollBudgetSeconds}s) pre pokusaja $($attempt + 1)." -Level "WARN" -Component "BgDriverDL"
            }
            break
        }
        if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
            break
        }

        $attempt++
        $res = $null
        try {
            Write-DriverStageStatus -State "DOWNLOADING" -HubStagedCount $stagedCount -WuDownloadedCount 0 -TotalCount $Devices.Count -CurrentItem "Batch Hub resolve ($($Devices.Count) uredjaja, pokusaj $attempt)..." -LocalSetupDir $LocalSetupDir
            $res = Invoke-RestMethod -Uri $resolveUrl -Method Post -Headers $headers -Body $reqBody -TimeoutSec 120 -ErrorAction Stop
            $consecutiveHttpErrors = 0
        } catch {
            $consecutiveHttpErrors++
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-HubBatchDriverResolveAndStage: Batch /api/drivers/resolve greska ($consecutiveHttpErrors/$maxConsecutiveHttpErrors, $resolveUrl): $($_.Exception.Message)" -Level "WARN" -Component "BgDriverDL"
            }
            if ($consecutiveHttpErrors -lt $maxConsecutiveHttpErrors) {
                if ($pollSw.Elapsed.TotalSeconds -ge $PollBudgetSeconds) {
                    break
                }
                if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
                    break
                }
                Start-Sleep -Seconds $PollIntervalSeconds
                continue
            }
            break
        }

        if (-not $res) { break }
        $allResults = @()
        if ($res.PSObject.Properties['results'] -and $res.results) {
            $allResults = @($res.results)
        }

        foreach ($entry in $allResults) {
            if (-not $entry) { continue }
            $eStatus = if ($entry.PSObject.Properties['status'] -and $entry.status) { [string]$entry.status } else { "" }
            $eUrl = if ($entry.PSObject.Properties['download_url'] -and $entry.download_url) { [string]$entry.download_url } else { "" }
            if ($eStatus -eq 'ready' -and -not [string]::IsNullOrWhiteSpace($eUrl)) {
                $fullDlUrl = if ($eUrl -notmatch '^https?://') { "$($HubUrl.TrimEnd('/'))/$($eUrl.TrimStart('/'))" } else { $eUrl }
                if (-not $downloadedUrls.Add($fullDlUrl)) { continue }

                $pkgName = if ($entry.PSObject.Properties['filename'] -and $entry.filename) { [string]$entry.filename } else { ("hub_" + [Guid]::NewGuid().ToString().Substring(0, 8) + ".cab") }
                $dlFile = Join-Path $StageDir $pkgName
                $dlHeaders = @{}
                if (-not [string]::IsNullOrWhiteSpace($ClientToken)) { $dlHeaders["X-ServisHub-Client-Token"] = $ClientToken }
                try {
                    Invoke-WebRequest -Uri $fullDlUrl -Headers $dlHeaders -OutFile $dlFile -TimeoutSec 120 -UseBasicParsing -ErrorAction Stop
                    if (Test-Path $dlFile) {
                        $subDir = Join-Path $StageDir ([System.IO.Path]::GetFileNameWithoutExtension($pkgName))
                        if (-not (Test-Path $subDir)) { New-Item -Path $subDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null }
                        if ($pkgName -match '\.cab$') {
                            & expand.exe "$dlFile" -F:* "$subDir" >$null 2>&1
                        } elseif ($pkgName -match '\.zip$') {
                            Expand-Archive -Path $dlFile -DestinationPath $subDir -Force -ErrorAction Stop
                        } elseif ($pkgName -match '\.(tar|tar\.gz|tgz)$') {
                            & tar.exe -xf "$dlFile" -C "$subDir" 2>$null
                        }
                        $stagedCount++
                        Write-DriverStageStatus -State "DOWNLOADING" -HubStagedCount $stagedCount -WuDownloadedCount 0 -TotalCount $Devices.Count -CurrentItem "Preuzet paket: $pkgName" -LocalSetupDir $LocalSetupDir
                    }
                } catch {
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "Invoke-HubBatchDriverResolveAndStage: Greska pri preuzimanju/raspakivanju $pkgName ($fullDlUrl): $($_.Exception.Message)" -Level "WARN" -Component "BgDriverDL"
                    }
                }
            }
        }

        $downloadingItems = @($allResults | Where-Object { $_ -and $_.PSObject.Properties['status'] -and [string]$_.status -eq 'downloading' })
        if ($downloadingItems.Count -eq 0) {
            break
        }
        if ($pollSw.Elapsed.TotalSeconds -ge $PollBudgetSeconds) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-HubBatchDriverResolveAndStage: Istekao budzet (${PollBudgetSeconds}s) za asinhroni download ($($downloadingItems.Count) paketa jos u toku)." -Level "WARN" -Component "BgDriverDL"
            }
            break
        }
        if ((Get-Command Test-ServisSkipRequested -ErrorAction SilentlyContinue) -and (Test-ServisSkipRequested)) {
            break
        }

        $elapsedPollSec = [int]$pollSw.Elapsed.TotalSeconds
        Write-DriverStageStatus -State "DOWNLOADING" -HubStagedCount $stagedCount -WuDownloadedCount 0 -TotalCount $Devices.Count -CurrentItem "ServiceHub preuzima $($downloadingItems.Count) OEM/Catalog paketa (${elapsedPollSec}s)..." -LocalSetupDir $LocalSetupDir
        Start-Sleep -Seconds $PollIntervalSeconds
    }

    return $stagedCount
}

function Invoke-BackgroundDriverDownloadWorker {
    <#
    .SYNOPSIS
        V354 Download-Only radnik: salje batch /api/drivers/resolve sa async_download pollingom u C:\setup\DriverStage\Hub
        i proverava pokrivenost pre WUA Driver Search & Download, STROGO BEZ instalacije!
    #>
    [CmdletBinding()]
    param(
        [string]$LocalSetupDir = "C:\setup"
    )

    $hubStageDir = Join-Path $LocalSetupDir "DriverStage\Hub"
    if (-not (Test-Path $hubStageDir)) {
        New-Item -Path $hubStageDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
    }

    try {
        if (-not (Test-Path "HKLM:\SOFTWARE\WIS")) {
            New-Item -Path "HKLM:\SOFTWARE\WIS" -Force -ErrorAction SilentlyContinue | Out-Null
        }
        Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuDownloadOnly" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
        if (-not (Test-Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU")) {
            New-Item -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" -Force -ErrorAction SilentlyContinue | Out-Null
        }
        Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" -Name "NoAutoUpdate" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "BackgroundDriverDownloadWorker: Upozorenje pri postavljanju NoAutoUpdate=1: $($_.Exception.Message)" -Level "WARN" -Component "BgDriverDL"
        }
    }

    $hubStagedCount = 0
    $wuDownloadedCount = 0
    $totalCount = 0

    try {
        Write-DriverStageStatus -State "SEARCHING" -HubStagedCount 0 -WuDownloadedCount 0 -TotalCount 0 -CurrentItem "Pretraga nedostajucih drajvera (Hub + WUA)..." -LocalSetupDir $LocalSetupDir

        # 1. Batch /api/drivers/resolve za problematicne PnP uredjaje + PCI Basic Display Adapter u C:\setup\DriverStage\Hub (BEZ pnputil /install!)
        $badDevices = @(Get-WisProblematicDevicesForStaging)

        $hubUrl = ""
        if (Get-Command Get-ServisHubEndpoint -ErrorAction SilentlyContinue) {
            try { $hubUrl = (Get-ServisHubEndpoint).TrimEnd('/') } catch {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "BackgroundDriverDownloadWorker: Upozorenje pri dohvatanju Hub URL-a: $($_.Exception.Message)" -Level "WARN" -Component "BgDriverDL"
                }
            }
        }
        $clientTok = ""
        if (Get-Command Get-ServisHubClientToken -ErrorAction SilentlyContinue) {
            try { $clientTok = Get-ServisHubClientToken } catch {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "BackgroundDriverDownloadWorker: Upozorenje pri dohvatanju ClientToken-a: $($_.Exception.Message)" -Level "WARN" -Component "BgDriverDL"
                }
            }
        }

        if ($badDevices.Count -gt 0 -and -not [string]::IsNullOrWhiteSpace($hubUrl)) {
            $hubStagedCount = Invoke-HubBatchDriverResolveAndStage -Devices $badDevices -HubUrl $hubUrl -ClientToken $clientTok -StageDir $hubStageDir -LocalSetupDir $LocalSetupDir -PollBudgetSeconds 480 -PollIntervalSeconds 10
        }

        # 2. Provera pokrivenosti DriverStage\Hub pre WUA Search & Download (Celina B)
        $hubCoverage = Get-WisStagedHubInfCoverage -StageDir $hubStageDir
        $uncoveredDevices = @()
        foreach ($bd in $badDevices) {
            if (-not (Test-WisDeviceCoveredByStagedHub -Device $bd -Coverage $hubCoverage)) {
                $uncoveredDevices += $bd
            }
        }

        $skipWuaCompletely = ($badDevices.Count -eq 0) -or ($uncoveredDevices.Count -eq 0 -and $hubCoverage.InfCount -gt 0)
        if ($skipWuaCompletely) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "BackgroundDriverDownloadWorker: Preskacem WUA Driver Search & Download jer su svi problematicni uredjaji i PCI GPU pokriveni paketima u C:\setup\DriverStage\Hub ($($hubCoverage.InfCount) .inf)." -Level "INFO" -Component "BgDriverDL"
            }
        } else {
            # IMP-119: Prikupi skup need-only HWID-ova (nepokriveni problematicni uredjaji + Get-WisDevicesNeedingOemDrivers)
            $needOnlyHwidSet = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
            foreach ($ud in $uncoveredDevices) {
                if (-not $ud -or -not $ud.HardwareID) { continue }
                foreach ($uh in @($ud.HardwareID)) {
                    $uhs = ([string]$uh).Trim()
                    if (-not [string]::IsNullOrWhiteSpace($uhs)) { [void]$needOnlyHwidSet.Add($uhs) }
                }
            }
            try {
                if (Get-Command Get-WisDevicesNeedingOemDrivers -ErrorAction SilentlyContinue) {
                    foreach ($nd in @(Get-WisDevicesNeedingOemDrivers)) {
                        if (-not $nd -or -not $nd.HardwareID) { continue }
                        if (Test-WisDeviceCoveredByStagedHub -Device $nd -Coverage $hubCoverage) { continue }
                        foreach ($nh in @($nd.HardwareID)) {
                            $nhs = ([string]$nh).Trim()
                            if (-not [string]::IsNullOrWhiteSpace($nhs)) { [void]$needOnlyHwidSet.Add($nhs) }
                        }
                    }
                }
            } catch {}
            $needOnlyHwids = @($needOnlyHwidSet)

            # 3. IMP-122: Asinhroni WUA BeginSearch sa 90s timeoutom + Download-Only filtriran (IMP-134 + IMP-105 + IMP-119)
            try {
                Write-DriverStageStatus -State "SEARCHING" -HubStagedCount $hubStagedCount -WuDownloadedCount $wuDownloadedCount -TotalCount $hubStagedCount -CurrentItem "Pretraga Windows Update kataloga drajvera (max 90s)..." -LocalSetupDir $LocalSetupDir
                $wuSession = New-Object -ComObject "Microsoft.Update.Session"
                $wuSearcher = $wuSession.CreateUpdateSearcher()
                $wuaSearchTimeoutSec = 90
                $searchJob = $wuSearcher.BeginSearch("IsInstalled=0 and Type='Driver'", $null, $null)
                $wuaSearchSw = [System.Diagnostics.Stopwatch]::StartNew()
                $wuaSearchTimedOut = $false
                while (-not $searchJob.IsCompleted) {
                    if ($wuaSearchSw.Elapsed.TotalSeconds -ge $wuaSearchTimeoutSec) {
                        $wuaSearchTimedOut = $true
                        try { $searchJob.RequestAbort() } catch {}
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "[IMP-122] BackgroundDriverDownloadWorker: WUA BeginSearch prekoracio timeout (${wuaSearchTimeoutSec}s) — pozvan RequestAbort(), nastavljam sa vec preuzetim Hub paketima ($hubStagedCount)." -Level "WARN" -Component "BgDriverDL"
                        }
                        break
                    }
                    Start-Sleep -Milliseconds 500
                }
                $wuaSearchSw.Stop()

                $searchResult = $null
                if (-not $wuaSearchTimedOut -and $searchJob.IsCompleted) {
                    $searchResult = $wuSearcher.EndSearch($searchJob)
                }

                if ($searchResult -and $searchResult.Updates -and $searchResult.Updates.Count -gt 0) {
                    $dlColl = New-Object -ComObject "Microsoft.Update.UpdateColl"
                    foreach ($u in $searchResult.Updates) {
                        # IMP-134 (Opcija A): Stroga blokada WUA Firmware/BIOS/UEFI/TPM/ME stavki
                        if (Test-WisWuaFirmwareUpdate -UpdateItem $u) {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "[FIRMWARE_BLOCK] [IMP-134] BackgroundDriverDownloadWorker: Blokirana WUA Firmware stavka '$($u.Title)'." -Level "WARN" -Component "BgDriverDL"
                            }
                            continue
                        }
                        # IMP-105: Filtriraj iskljucivo WUA drajvere ciji su ciljni HWID-ovi zaista pokriveni u DriverStage\Hub (bez odbacivanja po celom DriverClass-u)
                        if (Test-WisWuaDriverCoveredByStagedHub -UpdateItem $u -Coverage $hubCoverage) {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "BackgroundDriverDownloadWorker: Preskacem WUA drajver '$($u.Title)' jer su ciljni HWID-ovi vec pokriveni u DriverStage\Hub." -Level "INFO" -Component "BgDriverDL"
                            }
                            continue
                        }
                        # IMP-119: Odbaci WUA drajvere ciji HWID ne pripada needOnlyHwids (ne skidati vec instalirane drajvere -> 0x80240016)
                        if (-not (Test-WisWuaDriverMatchesTargetHwids -UpdateItem $u -TargetHwids $needOnlyHwids)) {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "[IMP-119] BackgroundDriverDownloadWorker: Preskacem WUA drajver '$($u.Title)' jer HWID ne pripada nedostajucim uredjajima (need-only)." -Level "INFO" -Component "BgDriverDL"
                            }
                            continue
                        }
                        if (-not $u.IsDownloaded) {
                            [void]$dlColl.Add($u)
                        } else {
                            $wuDownloadedCount++
                        }
                    }
                    $totalCount = $hubStagedCount + $wuDownloadedCount + $dlColl.Count
                    if ($dlColl.Count -gt 0) {
                        Write-DriverStageStatus -State "DOWNLOADING" -HubStagedCount $hubStagedCount -WuDownloadedCount $wuDownloadedCount -TotalCount $totalCount -CurrentItem "WUA Download ($($dlColl.Count) drajvera)..." -LocalSetupDir $LocalSetupDir
                        $downloader = $wuSession.CreateUpdateDownloader()
                        $downloader.Updates = $dlColl
                        $dlRes = $downloader.Download()
                        foreach ($u in $dlColl) {
                            if ($u.IsDownloaded) { $wuDownloadedCount++ }
                        }
                    }
                }
            } catch {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "BackgroundDriverDownloadWorker: WUA download upozorenje: $($_.Exception.Message)" -Level "WARN" -Component "BgDriverDL"
                }
            }
        }

        $totalCount = $hubStagedCount + $wuDownloadedCount
        $finalState = if ($totalCount -gt 0) { "READY_TO_INSTALL" } else { "NONE_NEEDED" }
        Write-DriverStageStatus -State $finalState -HubStagedCount $hubStagedCount -WuDownloadedCount $wuDownloadedCount -TotalCount $totalCount -CurrentItem "Preuzimanje zavrseno ($finalState)" -LocalSetupDir $LocalSetupDir
        return $true
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "BackgroundDriverDownloadWorker: Fatalna greska: $($_.Exception.Message)" -Level "WARN" -Component "BgDriverDL"
        }
        Write-DriverStageStatus -State "FAILED" -HubStagedCount $hubStagedCount -WuDownloadedCount $wuDownloadedCount -TotalCount $totalCount -CurrentItem $_.Exception.Message -LocalSetupDir $LocalSetupDir
        return $false
    }
}

function Start-BackgroundDriverDownloadWorker {
    [CmdletBinding()]
    param(
        [string]$LocalSetupDir = "C:\setup",
        [switch]$RunInline
    )

    try {
        if (-not (Test-Path "HKLM:\SOFTWARE\WIS")) {
            New-Item -Path "HKLM:\SOFTWARE\WIS" -Force -ErrorAction SilentlyContinue | Out-Null
        }
        Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuDownloadOnly" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
        if (-not (Test-Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU")) {
            New-Item -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" -Force -ErrorAction SilentlyContinue | Out-Null
        }
        Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" -Name "NoAutoUpdate" -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
    } catch {}

    if ($RunInline) {
        return (Invoke-BackgroundDriverDownloadWorker -LocalSetupDir $LocalSetupDir)
    }

    $modDir = $PSScriptRoot
    if (-not $modDir -or -not (Test-Path (Join-Path $modDir "WIS.Update.psm1"))) {
        $modDir = @("C:\setup\Skripte\Modules", "C:\setup\Modules") | Where-Object { Test-Path (Join-Path $_ "WIS.Update.psm1") } | Select-Object -First 1
    }
    if (-not $modDir) { return $false }

    $workerCmd = @"
`$ErrorActionPreference = 'Continue'
try {
    Import-Module '$modDir\WIS.Core.psm1' -Force -DisableNameChecking -ErrorAction SilentlyContinue
    Import-Module '$modDir\WIS.Hardware.psm1' -Force -DisableNameChecking -ErrorAction SilentlyContinue
    Import-Module '$modDir\WIS.Update.psm1' -Force -DisableNameChecking -ErrorAction SilentlyContinue
    Invoke-BackgroundDriverDownloadWorker -LocalSetupDir '$LocalSetupDir' | Out-Null
} catch {
    Write-DriverStageStatus -State 'FAILED' -WorkerPid 0 -CurrentItem (`$_.Exception.Message) -LocalSetupDir '$LocalSetupDir'
}
"@
    $encodedCmd = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($workerCmd))
    try {
        $proc = Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-EncodedCommand", $encodedCmd) -WindowStyle Hidden -PassThru -ErrorAction Stop
        if ($proc) {
            Write-DriverStageStatus -State "SEARCHING" -WorkerPid ([int]$proc.Id) -CurrentItem "Pokretanje Download-Only radnika..." -LocalSetupDir $LocalSetupDir
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Pokrenut BackgroundDriverDownloadWorker (Download-Only, PID: $($proc.Id))." -Level "SUCCESS" -Component "BgDriverDL"
            }
            return $true
        }
    } catch {
        Write-DriverStageStatus -State "FAILED" -WorkerPid 0 -CurrentItem $_.Exception.Message -LocalSetupDir $LocalSetupDir
    }
    return $false
}

function Invoke-PendingBrandAccountRenameFromStage {
    param(
        [string]$LocalSetupDir = "C:\setup"
    )
    try {
        $renameMarker = Join-Path $LocalSetupDir "pending-account-rename.json"
        if (-not (Test-Path -LiteralPath $renameMarker)) {
            return $false
        }
        if (-not (Get-Command Invoke-DeferredWisAccountRename -ErrorAction SilentlyContinue)) {
            $brandMod = @(
                (Join-Path $PSScriptRoot "WIS.Branding.psm1"),
                (Join-Path $LocalSetupDir "Skripte\Modules\WIS.Branding.psm1"),
                "C:\setup\Skripte\Modules\WIS.Branding.psm1"
            ) | Where-Object { Test-Path $_ } | Select-Object -First 1
            if ($brandMod) { Import-Module $brandMod -Force -DisableNameChecking -ErrorAction SilentlyContinue }
        }
        if (Get-Command Invoke-DeferredWisAccountRename -ErrorAction SilentlyContinue) {
            return [bool](Invoke-DeferredWisAccountRename -LocalSetupDir $LocalSetupDir)
        }
    } catch {}
    return $false
}

function Invoke-StagedDriverInstall {
    [CmdletBinding()]
    param(
        [string]$LocalSetupDir = "C:\setup"
    )

    $null = Confirm-WisQuarantinedInfs -LocalSetupDir $LocalSetupDir

    try {
        if (Test-Path "HKLM:\SOFTWARE\WIS") {
            Set-ItemProperty -Path "HKLM:\SOFTWARE\WIS" -Name "ServisWuDownloadOnly" -Value 0 -Type DWord -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU") {
            Remove-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" -Name "NoAutoUpdate" -Force -ErrorAction SilentlyContinue
        }
    } catch {}

    $hubStageDir = Join-Path $LocalSetupDir "DriverStage\Hub"
    $hubInstalled = 0
    $wuInstalled = 0
    $stageErrMsg = ""

    Write-DriverStageStatus -State "INSTALLING" -WorkerPid ([int]$PID) -CurrentItem "Instalacija lokalno preuzetih drajvera..." -LocalSetupDir $LocalSetupDir

    try {
        # 1. Lokalna instalacija C:\setup\DriverStage\Hub\*.inf sa IMP-54 zastitom i IMP-96 opservabilnoscu
        if (Test-Path $hubStageDir) {
            $pnpRes = Invoke-SafePnpUtilAddDriver -Path $hubStageDir -LocalSetupDir $LocalSetupDir -EmitPerInfProgress
            if ($pnpRes) { $hubInstalled = [int]$pnpRes.Processed }
        }

        # 2. Instalacija vec preuzetih WUA drajvera (IsDownloaded == true) sa V350-05 circuit-breakerom i IMP-96 progresom
        try {
            $wuSession = New-Object -ComObject "Microsoft.Update.Session"
            $wuSearcher = $wuSession.CreateUpdateSearcher()
            $searchResult = $wuSearcher.Search("IsInstalled=0 and Type='Driver'")
            if ($searchResult -and $searchResult.Updates -and $searchResult.Updates.Count -gt 0) {
                $readyUpdates = @()
                foreach ($u in $searchResult.Updates) {
                    # IMP-134 (Opcija A): Nikada ne instalirati WUA Firmware stavku
                    if (Test-WisWuaFirmwareUpdate -UpdateItem $u) {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "[FIRMWARE_BLOCK] [IMP-134] Invoke-StagedDriverInstall: Blokirana WUA Firmware stavka '$($u.Title)'." -Level "WARN" -Component "WinUpdate"
                        }
                        continue
                    }
                    if ($u.IsDownloaded) { $readyUpdates += $u }
                }
                $wuaTotal = $readyUpdates.Count
                $wuaIdx = 0
                $consecutivePnpTimeout = 0
                $consecutiveNotAllowed = 0
                foreach ($drv in $readyUpdates) {
                    $wuaIdx++
                    $drvTitle = try { [string]$drv.Title } catch { "WUA Driver #$wuaIdx" }
                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                        Write-ServisLog "[$wuaIdx/$wuaTotal] Instaliram WUA drajver: $drvTitle" -Level "INFO" -Component "WinUpdate"
                    }
                    if (Get-Command Send-IpcProgress -ErrorAction SilentlyContinue) {
                        $wuaPct = [int][math]::Min(97, 80 + [math]::Round(($wuaIdx / [double][math]::Max(1, $wuaTotal)) * 17.0))
                        Send-IpcProgress -Progress $wuaPct -Phase 2 -PhaseName "Drajveri" -SubPhase "WUA Instalacija ($wuaIdx/$wuaTotal)" -StatusMessage "[$wuaIdx/$wuaTotal] $drvTitle"
                    }
                    Write-DriverStageStatus -State "INSTALLING" -WorkerPid ([int]$PID) -HubStagedCount $hubInstalled -WuDownloadedCount $wuInstalled -TotalCount ($hubInstalled + $wuaTotal) -CurrentItem "[$wuaIdx/$wuaTotal] $drvTitle" -LocalSetupDir $LocalSetupDir

                    $drvInstalledOk = $false
                    $lastDrvHResult = ""
                    for ($drvTry = 1; $drvTry -le 2; $drvTry++) {
                        try {
                            $singleColl = New-Object -ComObject "Microsoft.Update.UpdateColl"
                            [void]$singleColl.Add($drv)
                            $installer = $wuSession.CreateUpdateInstaller()
                            $installer.Updates = $singleColl
                            $instRes = $installer.Install()
                            $resCode = [int]$instRes.ResultCode
                            $hResHex = ""
                            try {
                                $uRes0 = $instRes.GetUpdateResult(0)
                                if ($uRes0) { $hResHex = ("0x{0:X8}" -f $uRes0.HResult) }
                            } catch {}
                            $lastDrvHResult = $hResHex

                            if ($resCode -in @(2, 3)) {
                                $drvInstalledOk = $true
                                $wuInstalled++
                                break
                            } else {
                                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                    Write-ServisLog "InstallStaged [$wuaIdx/$wuaTotal]: Neuspeh '$drvTitle' (pokusaj $drvTry/2, ResultCode: $resCode, HResult: $hResHex)." -Level "WARN" -Component "WinUpdate"
                                }
                                if ($hResHex -in @("0x80248007", "0x80070103", "0x800701E0", "0x800701E2")) {
                                    break
                                }
                            }
                        } catch {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "InstallStaged [$wuaIdx/$wuaTotal]: Izuzetak pri instalaciji '$drvTitle' (pokusaj $drvTry/2): $($_.Exception.Message)" -Level "WARN" -Component "WinUpdate"
                            }
                        }
                        if (-not $drvInstalledOk -and $drvTry -lt 2) {
                            Start-Sleep -Seconds 3
                        }
                    }
                    if ($drvInstalledOk) {
                        $consecutivePnpTimeout = 0
                        $consecutiveNotAllowed = 0
                    } elseif ($lastDrvHResult -in @("0x800701E0", "0x800701E2")) {
                        $consecutiveNotAllowed = 0
                        $consecutivePnpTimeout++
                        if ($consecutivePnpTimeout -ge 2) {
                            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                Write-ServisLog "InstallStaged: Detektovano $consecutivePnpTimeout uzastopna PnP timeout koda ($lastDrvHResult). Kontrolisani restart ce osloboditi PnP stek — prekidam dalju WU petlju." -Level "WARN" -Component "WinUpdate"
                            }
                            break
                        }
                    } elseif ($lastDrvHResult -eq "0x80240016") {
                        $consecutivePnpTimeout = 0
                        $consecutiveNotAllowed++
                        if ($consecutiveNotAllowed -ge 3) { break }
                    } else {
                        $consecutivePnpTimeout = 0
                        $consecutiveNotAllowed = 0
                    }
                }
            }
        } catch {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "Invoke-StagedDriverInstall: Upozorenje pri WUA instalaciji: $($_.Exception.Message)" -Level "WARN" -Component "WinUpdate"
            }
        }
    } catch {
        $stageErrMsg = $_.Exception.Message
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "Invoke-StagedDriverInstall: Fatalna greska pri instalaciji drajvera: $stageErrMsg" -Level "ERROR" -Component "WinUpdate"
        }
    } finally {
        try {
            if (-not (Test-Path $LocalSetupDir)) {
                New-Item -Path $LocalSetupDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
            }
            Set-Content -Path (Join-Path $LocalSetupDir "driver-stage-installed.flag") -Value ([datetime]::UtcNow.ToString("o")) -Encoding UTF8 -Force -ErrorAction SilentlyContinue
        } catch {}

        if (-not [string]::IsNullOrWhiteSpace($stageErrMsg)) {
            Write-DriverStageStatus -State "FAILED" -WorkerPid 0 -HubStagedCount $hubInstalled -WuDownloadedCount $wuInstalled -TotalCount ($hubInstalled + $wuInstalled) -CurrentItem $stageErrMsg -LocalSetupDir $LocalSetupDir
        } else {
            Write-DriverStageStatus -State "DONE" -WorkerPid 0 -HubStagedCount $hubInstalled -WuDownloadedCount $wuInstalled -TotalCount ($hubInstalled + $wuInstalled) -CurrentItem "Staged drajveri instalirani" -LocalSetupDir $LocalSetupDir
        }
    }
}

function Invoke-PostRebootDriverFinalize {
    [CmdletBinding()]
    param(
        [string]$LocalSetupDir = "C:\setup"
    )

    try {
        $statusFile = Join-Path $LocalSetupDir "driver-stage-status.json"
        if (Test-Path -LiteralPath $statusFile) {
            $rawStatus = Get-Content -LiteralPath $statusFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
            if ($rawStatus -and ($rawStatus -match '"state"\s*:\s*"(SEARCHING|DOWNLOADING|INSTALLING)"')) {
                Write-DriverStageStatus -State "DONE" -WorkerPid 0 -CurrentItem "Ociscen zastareo pre-reboot status" -LocalSetupDir $LocalSetupDir
            }
        }
    } catch {}

    $null = Confirm-WisQuarantinedInfs -LocalSetupDir $LocalSetupDir

    # 1. Odlozeno DPI skaliranje nakon aktivacije pravog GPU drajvera
    $dpiFlag = Join-Path $LocalSetupDir "dpi-scaling-deferred.flag"
    if (Test-Path $dpiFlag -ErrorAction SilentlyContinue) {
        try {
            if (-not (Get-Command Set-OptimalDisplayScaling -ErrorAction SilentlyContinue)) {
                $brandMod = @(
                    (Join-Path $PSScriptRoot "WIS.Branding.psm1"),
                    (Join-Path $LocalSetupDir "Skripte\Modules\WIS.Branding.psm1")
                ) | Where-Object { Test-Path $_ } | Select-Object -First 1
                if ($brandMod) { Import-Module $brandMod -Force -DisableNameChecking -ErrorAction SilentlyContinue }
            }
            if (Get-Command Set-OptimalDisplayScaling -ErrorAction SilentlyContinue) {
                $null = Set-OptimalDisplayScaling
            }
        } catch {}
        Remove-Item -Path $dpiFlag -Force -ErrorAction SilentlyContinue
    }

    # 1b. V354 (V353-01 izolacija): Bez tihog preimenovanja naloga usred zive sesije posle restarta!
    # Ako je pending-account-rename.json zaostao, loguj WARN, suspenduj BitLocker i zatrazi kontrolisani restart.
    $pendingRenameMarker = Join-Path $LocalSetupDir "pending-account-rename.json"
    if (-not (Test-Path -LiteralPath $pendingRenameMarker) -and (Test-Path -LiteralPath "C:\setup\pending-account-rename.json")) {
        $pendingRenameMarker = "C:\setup\pending-account-rename.json"
    }
    if (Test-Path -LiteralPath $pendingRenameMarker) {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "PostRebootFinalize: Detektovan zaostali pending-account-rename.json posle restarta! Preimenovanje usred zive sesije je zabranjeno — trazim kontrolisani restart." -Level "WARN" -Component "Branding"
        }
        try {
            Suspend-BitLocker -MountPoint "C:" -RebootCount 1 -ErrorAction SilentlyContinue | Out-Null
        } catch {}
        try {
            $rebootFlagPath = Join-Path $LocalSetupDir "pending-controlled-reboot.flag"
            Set-Content -LiteralPath $rebootFlagPath -Value "pending-account-rename $([datetime]::UtcNow.ToString('o'))" -Encoding UTF8 -Force -ErrorAction SilentlyContinue
            if ($rebootFlagPath -ne "C:\setup\pending-controlled-reboot.flag") {
                Set-Content -LiteralPath "C:\setup\pending-controlled-reboot.flag" -Value "pending-account-rename $([datetime]::UtcNow.ToString('o'))" -Encoding UTF8 -Force -ErrorAction SilentlyContinue
            }
        } catch {}
    }

    # 1c. IMP-92: Garancija da su Location policy kljucevi otkljucani pred Fazu 5 (nakon eventualnog preimenovanja naloga)
    try {
        if (-not (Get-Command Disable-LocationPrivacyPrompts -ErrorAction SilentlyContinue)) {
            $brandModLoc = @(
                (Join-Path $PSScriptRoot "WIS.Branding.psm1"),
                (Join-Path $LocalSetupDir "Skripte\Modules\WIS.Branding.psm1"),
                "C:\setup\Skripte\Modules\WIS.Branding.psm1"
            ) | Where-Object { Test-Path $_ } | Select-Object -First 1
            if ($brandModLoc) { Import-Module $brandModLoc -Force -DisableNameChecking -ErrorAction SilentlyContinue }
        }
        if (Get-Command Disable-LocationPrivacyPrompts -ErrorAction SilentlyContinue) {
            Disable-LocationPrivacyPrompts
        }
    } catch {}

    # 2. Aktivni post-reboot oporavak drajvera ako Device Manager (ili PCI Basic Display Adapter) nije cist
    try {
        $dmCheck = if (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue) { Test-WisDeviceManagerClean } else { $null }
        $postBadDevices = @(Get-WisProblematicDevicesForStaging)
        $needsRecovery = ($dmCheck -and -not $dmCheck.Clean) -or ($postBadDevices.Count -gt 0)

        if ($needsRecovery) {
            $hubStageDir = Join-Path $LocalSetupDir "DriverStage\Hub"
            # (a) Prvo pokusaj lokalni C:\setup\DriverStage\Hub
            if (Test-Path $hubStageDir) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "PostRebootFinalize: Device Manager nije cist ($($postBadDevices.Count) uredjaja). Pokusavam lokalni DriverStage\Hub..." -Level "INFO" -Component "Drivers"
                }
                $null = Invoke-SafePnpUtilAddDriver -Path $hubStageDir -TimeoutSeconds 60 -LocalSetupDir $LocalSetupDir -EmitPerInfProgress
                Start-Sleep -Seconds 2
            }

            $dmCheck2 = if (Get-Command Test-WisDeviceManagerClean -ErrorAction SilentlyContinue) { Test-WisDeviceManagerClean } else { $null }
            $postBadDevices = @(Get-WisProblematicDevicesForStaging)
            $stillDirty = ($dmCheck2 -and -not $dmCheck2.Clean) -or ($postBadDevices.Count -gt 0)

            # (b) Ako greske i dalje ostanu, pokreni ciljani mrezni re-resolve (Pool -> batch /api/drivers/resolve -> ciljani WUA fallback)
            if ($stillDirty) {
                if (Get-Command Restore-ServisNetworkConnectivityIfNeeded -ErrorAction SilentlyContinue) {
                    $null = Restore-ServisNetworkConnectivityIfNeeded -WaitSeconds 15
                }
                $hubUrl = ""
                if (Get-Command Get-ServisHubEndpoint -ErrorAction SilentlyContinue) {
                    try { $hubUrl = (Get-ServisHubEndpoint).TrimEnd('/') } catch {}
                }
                $clientTok = ""
                if (Get-Command Get-ServisHubClientToken -ErrorAction SilentlyContinue) {
                    try { $clientTok = Get-ServisHubClientToken } catch {}
                }

                $missingHwids = @($postBadDevices | ForEach-Object { @($_.HardwareID) } | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
                if ($missingHwids.Count -gt 0 -and -not [string]::IsNullOrWhiteSpace($hubUrl)) {
                    $sysMfgP = ""
                    try {
                        $csP = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
                        if ($csP -and $csP.Manufacturer) { $sysMfgP = $csP.Manufacturer.Trim() }
                    } catch {}
                    $cleanModelP = Get-CleanComputerModel
                    try {
                        $null = Invoke-DriverPoolBundleInstall -HubUrl $hubUrl -CleanModel $cleanModelP -Manufacturer $sysMfgP -MissingHwids $missingHwids
                    } catch {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "PostRebootFinalize: Pool bundle re-resolve upozorenje: $($_.Exception.Message)" -Level "WARN" -Component "Drivers"
                        }
                    }

                    $postBadDevices = @(Get-WisProblematicDevicesForStaging)
                    if ($postBadDevices.Count -gt 0) {
                        $batchCnt = Invoke-HubBatchDriverResolveAndStage -Devices $postBadDevices -HubUrl $hubUrl -ClientToken $clientTok -StageDir $hubStageDir -LocalSetupDir $LocalSetupDir -PollBudgetSeconds 180 -PollIntervalSeconds 10
                        if ($batchCnt -gt 0 -and (Test-Path $hubStageDir)) {
                            $null = Invoke-SafePnpUtilAddDriver -Path $hubStageDir -TimeoutSeconds 60 -LocalSetupDir $LocalSetupDir -EmitPerInfProgress
                            Start-Sleep -Seconds 2
                        }
                    }
                }

                # (c) Ciljani WUA fallback samo ako je jos uvek ostalo nepokrivenih uredjaja
                $postBadDevices = @(Get-WisProblematicDevicesForStaging)
                if ($postBadDevices.Count -gt 0) {
                    $hubCovPost = Get-WisStagedHubInfCoverage -StageDir $hubStageDir
                    try {
                        $wuSessionP = New-Object -ComObject "Microsoft.Update.Session"
                        $wuSearcherP = $wuSessionP.CreateUpdateSearcher()
                        $wuResP = $wuSearcherP.Search("IsInstalled=0 and Type='Driver'")
                        if ($wuResP -and $wuResP.Updates -and $wuResP.Updates.Count -gt 0) {
                            $wuaTargetColl = New-Object -ComObject "Microsoft.Update.UpdateColl"
                            foreach ($uP in $wuResP.Updates) {
                                # IMP-134 (Opcija A): Stroga blokada WUA Firmware stavki
                                if (Test-WisWuaFirmwareUpdate -UpdateItem $uP) {
                                    if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                                        Write-ServisLog "[FIRMWARE_BLOCK] [IMP-134] PostRebootFinalize: Blokirana WUA Firmware stavka '$($uP.Title)'." -Level "WARN" -Component "WinUpdate"
                                    }
                                    continue
                                }
                                # IMP-105: Filtriraj iskljucivo WUA drajvere ciji su ciljni HWID-ovi vec pokriveni u DriverStage\Hub (bez odbacivanja po DriverClass-u)
                                if (Test-WisWuaDriverCoveredByStagedHub -UpdateItem $uP -Coverage $hubCovPost) {
                                    continue
                                }
                                if (-not $uP.EulaAccepted) { try { $uP.AcceptEula() } catch {} }
                                [void]$wuaTargetColl.Add($uP)
                            }
                            if ($wuaTargetColl.Count -gt 0) {
                                $dlP = $wuSessionP.CreateUpdateDownloader()
                                $dlP.Updates = $wuaTargetColl
                                $null = $dlP.Download()

                                $instCollP = New-Object -ComObject "Microsoft.Update.UpdateColl"
                                foreach ($uP in $wuaTargetColl) {
                                    if ($uP.IsDownloaded) { [void]$instCollP.Add($uP) }
                                }
                                if ($instCollP.Count -gt 0) {
                                    $instP = $wuSessionP.CreateUpdateInstaller()
                                    $instP.Updates = $instCollP
                                    $instP.ForceQuiet = $true
                                    $null = $instP.Install()
                                }
                            }
                        }
                    } catch {
                        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                            Write-ServisLog "PostRebootFinalize: Ciljani WUA fallback upozorenje: $($_.Exception.Message)" -Level "WARN" -Component "WinUpdate"
                        }
                    }
                }
            }
        }
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "PostRebootFinalize: Greska pri post-reboot oporavku drajvera: $($_.Exception.Message)" -Level "WARN" -Component "Drivers"
        }
    }
}

function Invoke-DeltaDriverHarvest {
    [CmdletBinding()]
    param(
        [string]$LocalSetupDir = "C:\setup"
    )

    if (-not (Test-Path $LocalSetupDir)) {
        New-Item -Path $LocalSetupDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
    }
    $lockFile = Join-Path $LocalSetupDir "delta-harvest.lock"
    $workExportDir = Join-Path $env:TEMP ("WIS_DeltaHarvest_" + [Guid]::NewGuid().ToString().Substring(0, 8))

    try {
        Set-Content -Path $lockFile -Value ([datetime]::UtcNow.ToString("o")) -Encoding UTF8 -Force -ErrorAction SilentlyContinue

        $hubUrl = ""
        if (Get-Command Get-ServisHubEndpoint -ErrorAction SilentlyContinue) {
            try { $hubUrl = (Get-ServisHubEndpoint).TrimEnd('/') } catch {}
        }
        if ([string]::IsNullOrWhiteSpace($hubUrl)) { return $false }

        $clientTok = ""
        if (Get-Command Get-ServisHubClientToken -ErrorAction SilentlyContinue) {
            try { $clientTok = Get-ServisHubClientToken } catch {}
        }

        $cleanModel = if (Get-Command Get-CleanComputerModel -ErrorAction SilentlyContinue) { Get-CleanComputerModel } else { "Unknown_Model" }
        if (Test-IsGenericComputerModel -CleanModel $cleanModel) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "DeltaHarvest: Detektovan genericki model ($cleanModel) — preskacem berbu." -Level "INFO" -Component "DriverHarvest"
            }
            return $true
        }
        $currBuildDelta = Get-CurrentWindowsBuildNumber

        # IMP-113: Cist aktivni Delta Harvest — samo aktivni oem*.inf prisutnih uredjaja (+ DCH Extension/Component), bez Class=Firmware i firmware/CFU obrazaca
        $activePkgs = @(Get-WisActiveOemDriverPackages -OsBuild $currBuildDelta)
        if ($activePkgs.Count -eq 0) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "DeltaHarvest: Nema aktivnih ne-firmware oem*.inf paketa za berbu ($cleanModel, OSBuild=$currBuildDelta)." -Level "INFO" -Component "DriverHarvest"
            }
            return $true
        }
        $driverInventory = @($activePkgs | ForEach-Object {
            [ordered]@{
                inf_name     = [string]$_.inf_name
                driver_ver   = [string]$_.driver_ver
                driver_class = [string]$_.driver_class
                hwids        = @($_.hwids)
                sha256       = [string]$_.sha256
                os_build     = [string]$currBuildDelta
            }
        })

        $deltaCheckUrl = "$hubUrl/api/drivers/pool/delta-check"
        $headers = @{ "Content-Type" = "application/json; charset=utf-8" }
        if (-not [string]::IsNullOrWhiteSpace($clientTok)) {
            $headers["X-ServisHub-Client-Token"] = $clientTok
        }
        $checkBody = ([ordered]@{
            model    = $cleanModel
            os_build = $currBuildDelta
            packages = $driverInventory
        } | ConvertTo-Json -Depth 5 -Compress)

        $checkRes = Invoke-RestMethod -Uri $deltaCheckUrl -Method Post -Headers $headers -Body $checkBody -TimeoutSec 30 -ErrorAction Stop
        if ($checkRes -and ($checkRes.harvest_needed -eq $false)) {
            if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                Write-ServisLog "DeltaHarvest: Svi aktivni OEM drajveri za model $cleanModel (OSBuild=$currBuildDelta) su vec u Driver Pool-u (0 MB upload)." -Level "INFO" -Component "DriverHarvest"
            }
            return $true
        }

        $missingInfs = @()
        if ($checkRes -and $checkRes.missing_infs) {
            $missingInfs = @($checkRes.missing_infs | ForEach-Object { ([string]$_).Trim().ToLowerInvariant() } | Where-Object { $_ -match '^oem\d+\.inf$' } | Select-Object -Unique)
        }
        if ($missingInfs.Count -eq 0) { return $true }

        New-Item -Path $workExportDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
        $exportedDeltaCount = 0
        $sysInfDir = if ($env:SystemRoot) { Join-Path $env:SystemRoot "INF" } else { "C:\Windows\INF" }
        foreach ($mInf in $missingInfs) {
            $srcInfCheck = Join-Path $sysInfDir $mInf
            if (Test-WisFirmwareOrCfuInf -InfPath $srcInfCheck -InfName $mInf) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "[FIRMWARE_BLOCK] DeltaHarvest: preskacem eksport Firmware/CFU paketa $mInf." -Level "INFO" -Component "DriverHarvest"
                }
                continue
            }
            $subOut = Join-Path $workExportDir ([System.IO.Path]::GetFileNameWithoutExtension($mInf))
            New-Item -Path $subOut -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
            & pnputil.exe /export-driver "$mInf" "$subOut" >$null 2>&1

            # Post-export verifikacija da eksportovani INF nije Class=Firmware ili CFU obrazac
            $exportedSubInfs = @(Get-ChildItem -LiteralPath $subOut -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue)
            $subBlocked = $false
            foreach ($esInf in $exportedSubInfs) {
                if (Test-WisFirmwareOrCfuInf -InfPath $esInf.FullName -InfName $esInf.Name) {
                    $subBlocked = $true
                    break
                }
            }
            if ($subBlocked) {
                Remove-Item -LiteralPath $subOut -Recurse -Force -ErrorAction SilentlyContinue
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "[FIRMWARE_BLOCK] DeltaHarvest: uklonjen eksportovani Firmware/CFU paket $mInf." -Level "INFO" -Component "DriverHarvest"
                }
            } elseif ($exportedSubInfs.Count -gt 0) {
                $exportedDeltaCount++
            }
        }
        if ($exportedDeltaCount -eq 0) {
            return $true
        }

        $tarGzPath = Join-Path $env:TEMP ("$cleanModel.delta.tar.gz")
        if (Test-Path -LiteralPath $tarGzPath -ErrorAction SilentlyContinue) { Remove-Item -LiteralPath $tarGzPath -Force -ErrorAction SilentlyContinue }
        & tar.exe -czf "$tarGzPath" -C "$workExportDir" . 2>$null
        $uploadedOk = $false
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $tarGzPath -ErrorAction SilentlyContinue) -and ((Get-Item -LiteralPath $tarGzPath).Length -gt 0)) {
            # Primarno HTTP upload samo nedostajucih aktivnih OEM paketa na ServiceHub uz os_build metapodatak
            $uploadedOk = [bool](Send-ModelDriverPackToServisHub -HubUrl $hubUrl -FilePath $tarGzPath -CleanModel $cleanModel -OsBuild $currBuildDelta)
            if ($uploadedOk) {
                if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
                    Write-ServisLog "DeltaHarvest: Uspesan HTTP upload aktivnih OEM drajvera ($exportedDeltaCount .inf, OSBuild=$currBuildDelta) za $cleanModel." -Level "SUCCESS" -Component "DriverHarvest"
                }
            } else {
                # SMB fallback strogo na \\<NasHost>\Servis\Drivers\Harvested\Archives\<Model>.tar (IMP-87)
                $nas = Get-ServisNasSettings
                if ($nas -and $nas.Enabled -eq "1" -and -not [string]::IsNullOrWhiteSpace($nas.NasHost)) {
                    $nasServisRoot = "\\$($nas.NasHost)\Servis"
                    $smbCtx = Connect-ServisNasUpdatesShare -Subfolder "Drivers"
                    try {
                        $uArgDh = if ($nas.Username -and $nas.Username -match "\\") { $nas.Username } else { "$($nas.NasHost)\$($nas.Username)" }
                        if (-not (Test-Path $nasServisRoot -ErrorAction SilentlyContinue)) {
                            if (-not [string]::IsNullOrWhiteSpace($nas.Password)) {
                                & net.exe use $nasServisRoot $nas.Password "/user:$uArgDh" /persistent:no >$null 2>&1
                            } else {
                                & net.exe use $nasServisRoot '""' /user:guest /persistent:no >$null 2>&1
                            }
                        }
                        if (Test-Path $nasServisRoot -ErrorAction SilentlyContinue) {
                            $nasArchivesDir = Join-Path $nasServisRoot "Drivers\Harvested\Archives"
                            if (-not (Test-Path $nasArchivesDir)) {
                                New-Item -Path $nasArchivesDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
                            }
                            $destFile = Join-Path $nasArchivesDir "$cleanModel.delta.tar.gz"
                            Copy-FileWithHeartbeat -SourcePath $tarGzPath -DestinationPath $destFile -Label "$cleanModel.delta.tar.gz" -HarvestLockPath $lockFile
                            $null = Send-ServisHubHarvestNotify -HubUrl $hubUrl -CleanModel $cleanModel -ArchiveFileName "$cleanModel.delta.tar.gz" -OsBuild $currBuildDelta
                            $uploadedOk = $true
                        }
                    } finally {
                        if ($smbCtx -and $smbCtx.UncShare) {
                            Disconnect-ServisNasUpdatesShare -UncShare $smbCtx.UncShare
                        }
                    }
                }
            }
            Remove-Item -LiteralPath $tarGzPath -Force -ErrorAction SilentlyContinue
        }
        return $uploadedOk
    } catch {
        if (Get-Command Write-ServisLog -ErrorAction SilentlyContinue) {
            Write-ServisLog "DeltaHarvest: Upozorenje: $($_.Exception.Message)" -Level "WARN" -Component "DriverHarvest"
        }
        return $false
    } finally {
        Remove-Item -Path $lockFile -Force -ErrorAction SilentlyContinue
        if (Test-Path $workExportDir) {
            Remove-Item -Path $workExportDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

Export-ModuleMember -Function `
    Get-WUQueueDisplay, `
    Format-WUProgress, `
    Get-WUConfigMode, `
    Get-WisQuarantinedInfs, `
    Add-WisQuarantinedInf, `
    Confirm-WisQuarantinedInfs, `
    Test-WisFirmwareOrCfuInf, `
    Test-WisWuaFirmwareUpdate, `
    Test-WisWuaDriverMatchesTargetHwids, `
    Restore-WisLocationConsentFromMarker, `
    Invoke-SafePnpUtilAddDriver, `
    Get-WisDevicesNeedingOemDrivers, `
    Invoke-WisEarlyOemPrefetch, `
    Get-WisActiveOemDriverPackages, `
    Get-CurrentWindowsBuildNumber, `
    Test-UpdatePackageBuildCompatible, `
    Test-IsGenericComputerModel, `
    Test-IsDriverUpdate, `
    Test-IsCumulativeUpdate, `
    Start-AppWorker, `
    Optimize-WUPerformance, `
    Invoke-NasUpdatePrePatch, `
    Invoke-DriverPoolBundleInstall, `
    Invoke-ModelDriversPreInstall, `
    Test-WisDeviceManagerReadyForHarvest, `
    Export-ServisHardwareDrivers, `
    Export-ServisNetworkDrivers, `
    Get-UpdateKbArticleId, `
    Send-UpdatePackageToServisHub, `
    Send-ModelDriverPackToServisHub, `
    Send-ServisHubHarvestNotify, `
    Copy-FileWithHeartbeat, `
    Connect-ServisNasUpdatesShare, `
    Disconnect-ServisNasUpdatesShare, `
    Save-UpdatePackageFromMsCatalog, `
    Export-ServisWindowsUpdates, `
    Invoke-WindowsUpdateCycle, `
    Invoke-WindowsUpdatePhase, `
    Restore-ServisNetworkConnectivityIfNeeded, `
    Invoke-Phase2Drivers, `
    Write-BackgroundWuStatus, `
    Start-BackgroundWindowsUpdateWorker, `
    Invoke-BackgroundWindowsUpdateWorker, `
    Invoke-WindowsUpdateSecondPass, `
    Wait-WindowsUpdateCompletionBarrier, `
    Write-DriverStageStatus, `
    Get-WisProblematicDevicesForStaging, `
    Get-WisStagedHubInfCoverage, `
    Test-WisDeviceCoveredByStagedHub, `
    Test-WisWuaDriverCoveredByStagedHub, `
    Invoke-HubBatchDriverResolveAndStage, `
    Invoke-BackgroundDriverDownloadWorker, `
    Start-BackgroundDriverDownloadWorker, `
    Invoke-StagedDriverInstall, `
    Invoke-PostRebootDriverFinalize, `
    Invoke-DeltaDriverHarvest

