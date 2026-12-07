# Runs outside the virtual environment it updates. All release bytes were signed
# and verified by the desktop before spawning this process.
$ErrorActionPreference = 'Stop'
$job = $PSScriptRoot
$ready = Join-Path $job 'ready'
$failed = Join-Path $job 'failed'
$runtime = Join-Path $env:LOCALAPPDATA 'BURNRATE\native-python'
$dataDir = Split-Path $runtime -Parent
$updates = Join-Path $dataDir 'updates'
$resultFile = Join-Path $updates 'wheel-update-error.txt'
$diagLog = Join-Path $updates 'last-wheel-update.log'
$runDir = Join-Path $dataDir 'run'
$stopMarker = Join-Path $runDir 'stopped'
$backupRuntime = Join-Path $job 'previous-runtime'
$python = Join-Path $runtime 'Scripts\python.exe'
$pythonw = Join-Path $runtime 'Scripts\pythonw.exe'
$lock = $null
$wheelLock = $null
$desktop = $null
$desktopParent = $null
$desktopExited = $false
$installStarted = $false
$createdStopMarker = $false
$phase = 'preparing'

function Get-ProcessRecord([int]$ProcessId) {
    Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId"
}

function Get-NormalizedPath([string]$PathValue) {
    if ([string]::IsNullOrWhiteSpace($PathValue)) { return '' }
    try { return [IO.Path]::GetFullPath($PathValue).TrimEnd('\', '/') } catch { return $PathValue.TrimEnd('\', '/') }
}

function Invoke-NativeLogged([string]$Executable, [string[]]$Arguments, [string]$LogPath, [switch]$Append) {
    # Windows PowerShell 5.1 turns any native stderr line into a terminating
    # ErrorRecord when redirected (*> / 2>&1) under $ErrorActionPreference='Stop'.
    # Capture all streams cleanly under Continue and rely on $LASTEXITCODE.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($Append) {
            & $Executable @Arguments *>> $LogPath
        } else {
            & $Executable @Arguments *> $LogPath
        }
        return [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Get-CollectorPorts {
    $ports = [System.Collections.Generic.List[int]]::new()
    $ports.Add(17331)
    if ($request -and $request.PSObject.Properties['collectorPort']) {
        $reqPort = 0
        if ([int]::TryParse([string]$request.collectorPort, [ref]$reqPort) -and $reqPort -ge 1 -and $reqPort -le 65535 -and -not $ports.Contains($reqPort)) {
            $ports.Add($reqPort)
        }
    }
    $portFile = Join-Path $runDir 'burnrate.port'
    if (Test-Path -LiteralPath $portFile -PathType Leaf) {
        try {
            $item = Get-Item -LiteralPath $portFile
            if (-not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                $rawPort = (Get-Content -LiteralPath $portFile -Raw -Encoding UTF8).Trim()
                $filePort = 0
                if ([int]::TryParse($rawPort, [ref]$filePort) -and $filePort -ge 1 -and $filePort -le 65535 -and -not $ports.Contains($filePort)) {
                    $ports.Add($filePort)
                }
            }
        } catch {
            # Ignore unreadable port files and rely on known ports.
        }
    }
    return @($ports)
}

function Get-CollectorRecords {
    $ports = @(Get-CollectorPorts)
    $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object {
        ($_.LocalPort -in $ports) -and $_.LocalAddress -in '127.0.0.1','::1','0.0.0.0','::','::ffff:127.0.0.1'
    })
    $owners = @($listeners.OwningProcess | Where-Object { $_ -and $_ -gt 0 } | Sort-Object -Unique)
    if ($owners.Count -eq 0) { return }
    $pattern = '^(?:"[^"]+"|\S+)\s+(?:-I\s+)?-m\s+spend_app\.service(?:\s+(?:--host\s+(?:127\.0\.0\.1|localhost)|--port\s+\d+|--app\s+spend_app\.api:app))*\s*$'
    $managedExes = @((Get-NormalizedPath $python), (Get-NormalizedPath $pythonw))
    $baseDirs = @((Get-NormalizedPath (Split-Path $request.basePython -Parent)))
    if ($request.basePythonDirs) {
        foreach ($dir in @($request.basePythonDirs)) {
            if ($dir) { $baseDirs += (Get-NormalizedPath ([string]$dir)) }
        }
    }
    $allowedBase = @($baseDirs | Where-Object { $_ } | Sort-Object -Unique | ForEach-Object {
        (Get-NormalizedPath (Join-Path $_ 'python.exe'))
        (Get-NormalizedPath (Join-Path $_ 'pythonw.exe'))
    })
    $records = [System.Collections.Generic.List[object]]::new()
    $seenPids = [System.Collections.Generic.HashSet[int]]::new()
    foreach ($ownerPid in $owners) {
        $record = Get-ProcessRecord ([int]$ownerPid)
        if (-not $record -or $record.CommandLine -notmatch $pattern) {
            throw 'The collector could not be identified.'
        }
        $recordExe = Get-NormalizedPath $record.ExecutablePath
        if ($recordExe -in $managedExes) {
            if ($seenPids.Add([int]$record.ProcessId)) { $records.Add($record) }
            continue
        }
        if ($recordExe -notin $allowedBase) {
            throw 'The listener is outside the managed Python runtime.'
        }
        $parent = Get-ProcessRecord $record.ParentProcessId
        $parentExe = if ($parent) { Get-NormalizedPath $parent.ExecutablePath } else { '' }
        if (-not $parent -or $parentExe -notin $managedExes -or
            $parent.CommandLine -notmatch $pattern -or $parent.CreationDate -gt $record.CreationDate) {
            throw 'The listener is outside the managed Python runtime.'
        }
        if ($seenPids.Add([int]$record.ProcessId)) { $records.Add($record) }
        if ($seenPids.Add([int]$parent.ProcessId)) { $records.Add($parent) }
    }
    return @($records)
}

function Stop-VerifiedCollector($record) {
    $p = Get-Process -Id $record.ProcessId -ErrorAction SilentlyContinue
    if (-not $p) { return }
    try {
        $null = $p.Handle
        $current = Get-ProcessRecord $record.ProcessId
        if (-not $current -or $current.CreationDate -ne $record.CreationDate -or
            $current.ExecutablePath -ne $record.ExecutablePath -or $current.CommandLine -ne $record.CommandLine) {
            return
        }
        $p.Kill()
        if (-not $p.WaitForExit(8000)) { throw 'The collector did not exit.' }
    } catch [System.InvalidOperationException] {
        if (-not $p.HasExited) { throw }
    } finally {
        $p.Dispose()
    }
}

function Stop-AllVerifiedCollectors {
    for ($attempt = 0; $attempt -lt 3; $attempt++) {
        $found = @(Get-CollectorRecords)
        if ($found.Count -eq 0) { return }
        foreach ($record in $found) { Stop-VerifiedCollector $record }
        Start-Sleep -Milliseconds 250
    }
    if (@(Get-CollectorRecords).Count) { throw 'A collector is still listening.' }
}

function Save-FailureDiagnostics([string]$ErrorMessage) {
    $lines = [System.Collections.Generic.List[string]]::new()
    $lines.Add("phase: $phase")
    $lines.Add("error: $ErrorMessage")
    foreach ($name in @('ensurepip.log', 'pip.log', 'backup.log', 'startup-check.log')) {
        $p = Join-Path $job $name
        if (Test-Path -LiteralPath $p -PathType Leaf) {
            try {
                $tail = @(Get-Content -LiteralPath $p -Tail 40 -ErrorAction SilentlyContinue)
                if ($tail.Count -gt 0) {
                    $lines.Add("--- $name ---")
                    foreach ($line in $tail) { $lines.Add([string]$line) }
                }
            } catch {
                # Best effort diagnostics capture.
            }
        }
    }
    try {
        Set-Content -LiteralPath $diagLog -Value ($lines -join [Environment]::NewLine) -Encoding UTF8
    } catch {
        # Best effort diagnostics capture.
    }
}

function Start-Desktop {
    $app = Start-Process -FilePath $pythonw -ArgumentList '-I -m spend_app desktop' -WorkingDirectory $dataDir -PassThru
    if ($app.WaitForExit(2500) -and $app.ExitCode -ne 0) { throw 'The desktop did not launch.' }
}

try {
    $request = Get-Content -LiteralPath (Join-Path $job 'request.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($job -notmatch '\\wheel-[a-zA-Z0-9_]+$' -or (Split-Path $job -Parent) -ne $updates -or
        $request.runtime -ne $runtime -or $request.version -notmatch '^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$' -or
        $request.wheel -ne "burnrate-$($request.version)-py3-none-any.whl" -or $request.sha256 -notmatch '^[0-9a-f]{64}$') {
        throw 'The update request did not match the managed runtime.'
    }
    foreach ($directory in $runtime, $updates, $job) {
        if ((Get-Item -LiteralPath $directory).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'The runtime or update folder is redirected.'
        }
    }
    $wheel = Join-Path $job $request.wheel
    $lock = [IO.File]::Open((Join-Path $updates 'wheel-update.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    $wheelLock = [IO.File]::Open($wheel, 'Open', 'Read', 'Read')
    $desktop = Get-Process -Id ([int]$request.desktopPid)
    $null = $desktop.Handle
    $desktopParent = $null
    $desktopRecord = Get-ProcessRecord ([int]$request.desktopPid)
    $managedDesktopExes = @((Get-NormalizedPath $python), (Get-NormalizedPath $pythonw))
    if ($desktopRecord -and $desktopRecord.ParentProcessId) {
        $parentRec = Get-ProcessRecord $desktopRecord.ParentProcessId
        $parentExePath = if ($parentRec) { Get-NormalizedPath $parentRec.ExecutablePath } else { '' }
        if ($parentRec -and $parentExePath -in $managedDesktopExes) {
            $desktopParent = Get-Process -Id $parentRec.ProcessId -ErrorAction SilentlyContinue
        }
    }
    $null = @(Get-CollectorRecords)
    New-Item -Path $ready -ItemType File | Out-Null
    if (-not $desktop.WaitForExit(45000)) { throw 'The desktop did not exit.' }
    if ($desktopParent) {
        [void]$desktopParent.WaitForExit(5000)
    }
    $desktopExited = $true

    $phase = 'stopping the collector'
    if (Test-Path -LiteralPath $runDir -PathType Container) {
        $runItem = Get-Item -LiteralPath $runDir
        if (-not ($runItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -and -not (Test-Path -LiteralPath $stopMarker)) {
            Set-Content -LiteralPath $stopMarker -Value 'wheel-update' -Encoding ASCII
            $createdStopMarker = $true
        }
    }
    Stop-AllVerifiedCollectors

    $phase = 'backing up usage and preferences'
    $dbPath = [string]$request.database
    if ($dbPath -and (Test-Path -LiteralPath $dbPath -PathType Leaf)) {
        $backupScript = Join-Path $job 'backup_db.py'
        Set-Content -LiteralPath $backupScript -Encoding UTF8 -Value @'
import shutil, sqlite3, sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

db = Path(sys.argv[1]).resolve(strict=True)
folder = db.parent / "backups"
folder.mkdir(exist_ok=True)
stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
backup = folder / f"pre-wheel-update-{stamp}.db"
with backup.open("xb"):
    pass
with closing(sqlite3.connect(str(db), timeout=30)) as source:
    with closing(sqlite3.connect(str(backup), timeout=30)) as dest:
        source.backup(dest, pages=1024)
        if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise SystemExit("The backup failed its integrity check")
prefs = db.parent / "native-window.json"
if prefs.is_file():
    shutil.copy2(prefs, folder / f"native-window.pre-wheel-update-{stamp}.json")
'@
        $backupRc = Invoke-NativeLogged $python @('-I', $backupScript, $dbPath) (Join-Path $job 'backup.log')
        if ($backupRc -ne 0) { throw 'Could not create a verified database backup.' }
    }

    $phase = 'backing up the desktop runtime'
    Copy-Item -LiteralPath $runtime -Destination $backupRuntime -Recurse
    if (-not (Test-Path -LiteralPath (Join-Path $backupRuntime 'Scripts\pythonw.exe'))) {
        throw 'The previous runtime did not back up completely.'
    }

    $phase = 'rebuilding the desktop runtime'
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        $wheelLock.Position = 0
        $digest = [BitConverter]::ToString($sha256.ComputeHash($wheelLock)).Replace('-', '')
    } finally {
        $sha256.Dispose()
    }
    if ($digest -ne $request.sha256) {
        throw 'The staged wheel changed after signature verification.'
    }
    Stop-AllVerifiedCollectors
    $installStarted = $true
    $pipLog = Join-Path $job 'pip.log'
    # Windows PowerShell 5.1 drops double quotes from a native argument, so the code has none.
    $hasPipRc = Invoke-NativeLogged $python @('-I', '-c', 'import importlib.util,sys; sys.exit(0 if importlib.util.find_spec(''pip'') else 1)') (Join-Path $job 'ensurepip.log')
    if ($hasPipRc -ne 0) {
        $ensureRc = Invoke-NativeLogged $python @('-I', '-m', 'ensurepip', '--upgrade') (Join-Path $job 'ensurepip.log') -Append
        if ($ensureRc -ne 0) { throw 'Could not prepare pip in the managed runtime.' }
    }
    $installRc = Invoke-NativeLogged $python @('-I', '-m', 'pip', '--isolated', '--disable-pip-version-check', 'install', '--no-index', '--no-deps', '--force-reinstall', '--no-warn-script-location', '--no-input', $wheel) $pipLog
    if ($installRc -ne 0) { throw 'The wheel installation failed.' }
    $checkRc = Invoke-NativeLogged $python @('-I', '-m', 'pip', '--isolated', '--disable-pip-version-check', 'check') $pipLog -Append
    if ($checkRc -ne 0) {
        $signedReqs = Join-Path $job 'requirements-runtime.txt'
        $extractScript = Join-Path $job 'extract_reqs.py'
        Set-Content -LiteralPath $extractScript -Encoding UTF8 -Value @'
import sys, zipfile
from pathlib import Path

wheel_path, dest_path = Path(sys.argv[1]), Path(sys.argv[2])
with zipfile.ZipFile(wheel_path, "r") as archive:
    member = next((n for n in archive.namelist() if n.endswith("burnrate-notices/requirements-runtime.txt")), None)
    if member is None:
        raise SystemExit(2)
    dest_path.write_bytes(archive.read(member))
'@
        $extractRc = Invoke-NativeLogged $python @('-I', $extractScript, $wheel, $signedReqs) $pipLog -Append
        if ($extractRc -eq 0 -and (Test-Path -LiteralPath $signedReqs -PathType Leaf)) {
            $depsRc = Invoke-NativeLogged $python @('-I', '-m', 'pip', '--isolated', '--disable-pip-version-check', 'install', '--require-hashes', '--no-warn-script-location', '--no-input', '-r', $signedReqs) $pipLog -Append
            if ($depsRc -eq 0) {
                $checkRc = Invoke-NativeLogged $python @('-I', '-m', 'pip', '--isolated', '--disable-pip-version-check', 'check') $pipLog -Append
            }
        }
    }
    if ($checkRc -ne 0) { throw 'The updated runtime needs different dependencies.' }
    $verifyRc = Invoke-NativeLogged $python @('-I', '-c', 'import sys; import spend_app; from spend_app.wealthfront_window import load_ui_html; assert spend_app.__version__ == sys.argv[1]; assert load_ui_html()', [string]$request.version) (Join-Path $job 'startup-check.log')
    if ($verifyRc -ne 0) { throw 'The updated desktop did not pass its startup checks.' }
    Set-Content -LiteralPath $resultFile -Value '' -Encoding UTF8
    if (Test-Path -LiteralPath $diagLog) {
        Remove-Item -LiteralPath $diagLog -Force -ErrorAction SilentlyContinue
    }
    if ($createdStopMarker -and (Test-Path -LiteralPath $stopMarker)) {
        Remove-Item -LiteralPath $stopMarker -Force -ErrorAction SilentlyContinue
        $createdStopMarker = $false
    }
    Start-Desktop
} catch {
    $detail = ([string]$_.Exception.Message -replace '\s+', ' ').Trim()
    if ($detail.Length -gt 220) { $detail = $detail.Substring(0, 217) + '...' }
    $message = if ($detail) {
        "Update stopped while $phase ($detail). The previous version is available."
    } else {
        "Update stopped while $phase. The previous version is available."
    }
    Set-Content -LiteralPath (Join-Path $job 'worker-error.txt') -Value $_.Exception.Message -Encoding UTF8
    Save-FailureDiagnostics ([string]$_.Exception.Message)
    if ($installStarted) {
        try {
            try { Stop-AllVerifiedCollectors } catch { }
            $saved = Get-Item -LiteralPath $backupRuntime
            $failedRuntime = Join-Path $job 'failed-runtime'
            if ($saved.Parent.FullName -ne $job -or ($saved.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                (Test-Path -LiteralPath $failedRuntime) -or (Get-Item -LiteralPath $runtime).FullName -ne $runtime) {
                throw 'The saved runtime could not be verified for restoration.'
            }
            $restored = $false
            for ($tryMove = 0; $tryMove -lt 5; $tryMove++) {
                try {
                    Move-Item -LiteralPath $runtime -Destination $failedRuntime
                    Move-Item -LiteralPath $backupRuntime -Destination $runtime
                    $restored = $true
                    break
                } catch {
                    if ($tryMove -ge 4) { throw }
                    Start-Sleep -Milliseconds 500
                }
            }
            if (-not $restored) { throw 'Could not restore the previous runtime.' }
        } catch {
            $message = 'The desktop update needs recovery. The previous runtime is saved in the updates folder.'
        }
    }
    Set-Content -LiteralPath $failed -Value $message -Encoding UTF8
    if ($lock) { Set-Content -LiteralPath $resultFile -Value $message -Encoding UTF8 }
    if ($createdStopMarker -and (Test-Path -LiteralPath $stopMarker)) {
        Remove-Item -LiteralPath $stopMarker -Force -ErrorAction SilentlyContinue
        $createdStopMarker = $false
    }
    if ($desktopExited -and (Test-Path -LiteralPath $pythonw)) { Start-Desktop }
    exit 1
} finally {
    if ($createdStopMarker -and (Test-Path -LiteralPath $stopMarker)) {
        Remove-Item -LiteralPath $stopMarker -Force -ErrorAction SilentlyContinue
    }
    if ($desktopParent) { $desktopParent.Dispose() }
    if ($desktop) { $desktop.Dispose() }
    if ($wheelLock) { $wheelLock.Dispose() }
    if ($lock) { $lock.Dispose() }
}
