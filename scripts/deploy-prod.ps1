#Requires -Version 7
<#
.SYNOPSIS
Two-command production release for BURNRATE: prepare ahead of time, then deploy.

.DESCRIPTION
-PrepareCandidate (on the release-prep/<version> branch, version bump and notes committed) builds
and pins the hub image candidate, opens the release pull request, waits until its checks are green,
and pre-pulls the image on the hub. Nothing in production changes.

-Deploy is the owner's single instruction. It merges the green release pull request, signs and
pushes the version tag with the owner's trusted SSH key, then runs the desktop packaging and the
verified hub rollout side by side. The release is published only when the hub runs the matching
image digest and is healthy; otherwise nothing is published and the hub is put back. It prints one
result: the public update link, the hub's running digest and health, and the elapsed time counted
from the instruction.

-UpdateDesktop installs an already-published release into this PC's managed runtime after checking
its tag signature, wheel hash, minisign signature and build attestation.

See docs/releasing.md.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$')]
    [string]$Version,

    [switch]$PrepareCandidate,
    [switch]$Deploy,
    [switch]$SkipLocalChecks,
    [ValidatePattern('^[\w.-]+$')]
    [string]$HubHost = "tk-server",
    [ValidateRange(60, 3600)]
    [int]$BudgetSeconds = 300,
    [switch]$UpdateDesktop
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

function Step([string]$Msg) {
    Write-Host "`n==> $Msg" -ForegroundColor Cyan
}

function Invoke-Checked([string]$Exe, [string[]]$CommandArgs) {
    & $Exe @CommandArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed ($LASTEXITCODE): $Exe $($CommandArgs -join ' ')"
    }
}

if ($PrepareCandidate -and $Deploy) {
    throw "Prepare first, then deploy: pass -PrepareCandidate or -Deploy, not both."
}
if (-not ($PrepareCandidate -or $Deploy -or $UpdateDesktop)) {
    throw "Choose -PrepareCandidate (ahead of time), -Deploy (the release) or -UpdateDesktop."
}

$repoRoot = (git rev-parse --show-toplevel).Trim()
Push-Location $repoRoot
try {
    $tag = "v$Version"
    $py = Join-Path $repoRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $py)) { $py = "python" }
    $helper = Join-Path $repoRoot "scripts\release_deploy.py"

    if ($PrepareCandidate) {
        if (-not $SkipLocalChecks) {
            Step "Running local security, packaging, and secret-scan gates"
            Invoke-Checked $py @("-m", "pytest", "-q", "tests_spend/test_security_runtime.py", "tests_spend/test_packaging.py")
            Invoke-Checked $py @(".github/scripts/redacted_secret_scan.py")
        }
        Step "Preparing ${tag}: hub image candidate, release pull request, green checks, image on the hub"
        & $py $helper prepare --version $Version --hub-host $HubHost
        if ($LASTEXITCODE -ne 0) { throw "Preparing $tag stopped (exit $LASTEXITCODE); see the detail above." }
        return
    }

    if ($Deploy) {
        # Local checks ran at prepare time on the same commit; repeating them here would only add
        # to the time counted from the owner's instruction.
        Step "Deploying $tag (budget $BudgetSeconds s)"
        $lines = @(& $py $helper deploy --version $Version --hub-host $HubHost --budget $BudgetSeconds)
        $code = $LASTEXITCODE
        $result = $null
        if ($lines.Count -gt 0) {
            try { $result = $lines[-1] | ConvertFrom-Json } catch { $result = $null }
        }
        if ($null -eq $result) { throw "The deploy helper returned no result (exit $code)." }
        $color = if ($result.status -eq "ok") { "Green" } else { "Red" }
        Write-Host ""
        Write-Host "Result:       $($result.status)  $($result.detail)" -ForegroundColor $color
        Write-Host "Update link:  $($result.update_link)"
        if ($result.hub) {
            Write-Host "Hub digest:   $($result.hub.running)"
            Write-Host "Hub health:   $($result.hub.health)"
        }
        $verdict = if ($result.within_budget) { "within" } else { "OVER" }
        Write-Host "Elapsed:      $($result.elapsed_seconds) s ($verdict the $($result.budget_seconds) s budget)"
        if ($code -ne 0) { exit $code }
    }

    if ($UpdateDesktop) {
        Step "Checking the owner-signed $tag against the trusted keys on prod"
        Invoke-Checked git @("fetch", "--quiet", "--no-tags", "origin", "+refs/tags/${tag}:refs/tags/$tag", "+refs/heads/prod:refs/remotes/origin/prod")
        $signers = New-TemporaryFile
        try {
            $trusted = git show "origin/prod:.github/release-allowed-signers"
            if ($LASTEXITCODE -ne 0) { throw "prod has no .github/release-allowed-signers" }
            [IO.File]::WriteAllLines($signers.FullName, [string[]]$trusted)
            Invoke-Checked git @("-c", "gpg.ssh.allowedSignersFile=$($signers.FullName)", "-c", "gpg.minTrustLevel=fully", "verify-tag", $tag)
        } finally {
            Remove-Item -LiteralPath $signers.FullName -Force -ErrorAction SilentlyContinue
        }
        $expectedCommit = (git rev-parse --verify "$tag^{commit}").Trim()
        if ($LASTEXITCODE -ne 0 -or $expectedCommit -notmatch '^[0-9a-f]{40}$') {
            throw "Could not resolve the signed release tag"
        }
        git merge-base --is-ancestor $expectedCommit origin/prod
        if ($LASTEXITCODE -ne 0) { throw "$tag is not on prod." }

        Step "Upgrading local managed desktop runtime to $Version"
        $runtime = Join-Path $env:LOCALAPPDATA "BURNRATE\native-python"
        $pyExe = Join-Path $runtime "Scripts\python.exe"
        $pywExe = Join-Path $runtime "Scripts\pythonw.exe"
        if (-not (Test-Path $pyExe)) { throw "Managed runtime not found at $runtime" }

        $tmpDir = Join-Path $env:TEMP ("burnrate-deploy-" + [guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
        try {
            $whlName = "burnrate-$Version-py3-none-any.whl"
            Invoke-Checked gh @("release", "download", $tag, "--pattern", $whlName, "--pattern", "$whlName.sig", "--pattern", "native-latest.json", "--dir", $tmpDir)
            $feed = Get-Content -Raw -Encoding UTF8 (Join-Path $tmpDir "native-latest.json") | ConvertFrom-Json
            $whlPath = Join-Path $tmpDir $whlName
            $actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $whlPath).Hash.ToLowerInvariant()
            if ($actualHash -ne $feed.wheel.sha256.ToLowerInvariant()) {
                throw "Downloaded wheel SHA-256 mismatch!"
            }

            $verifyWheel = "import sys; from pathlib import Path; from spend_app.native_update import verify_minisign_file; p=Path(sys.argv[1]); verify_minisign_file(p, Path(str(p)+'.sig').read_text(encoding='utf-8'), expected_file=p.name, expected_version=sys.argv[2])"
            Invoke-Checked $pyExe @("-I", "-c", $verifyWheel, $whlPath, $Version)
            Invoke-Checked gh @("attestation", "verify", $whlPath, "--repo", "kamol-nazarov/myBurnRate",
                "--signer-workflow", "kamol-nazarov/myBurnRate/.github/workflows/release.yml",
                "--source-ref", "refs/tags/$tag", "--source-digest", $expectedCommit)

            # Stop running desktop & service cleanly
            Get-CimInstance Win32_Process | Where-Object {
                $_.CommandLine -match "spend_app\s+desktop" -or $_.CommandLine -match "spend_app\.service\s+--port\s+17331"
            } | ForEach-Object {
                Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
            }
            Start-Sleep -Seconds 2

            Invoke-Checked $pyExe @("-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "install", "--no-index", "--no-deps", "--force-reinstall", "--no-input", $whlPath)
            Invoke-Checked $pyExe @("-I", "-c", "import spend_app; assert spend_app.__version__ == '$Version'")
            Start-Process -FilePath $pywExe -ArgumentList "-I -m spend_app desktop" -WorkingDirectory (Split-Path $runtime -Parent)
            Write-Host "Local BURNRATE desktop restarted on v$Version." -ForegroundColor Green
        } finally {
            if (Test-Path -LiteralPath $tmpDir) {
                $ownedTemp = Get-Item -LiteralPath $tmpDir
                $parent = (Resolve-Path -LiteralPath $env:TEMP).Path
                if ($ownedTemp.Parent.FullName -eq $parent -and
                    $ownedTemp.Name -match '^burnrate-deploy-[0-9a-f]{32}$' -and
                    -not ($ownedTemp.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                    Remove-Item -LiteralPath $ownedTemp.FullName -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
        }
    }
} finally {
    Pop-Location
}
