# frago installation script for Windows via WSL (PowerShell 5.1+ / PowerShell 7+)
#
# Usage:
#   irm https://frago.ai/install-wsl.ps1 | iex
#   .\install-wsl.ps1 [-Source auto|cn|official] [-NoStart] [-Distro Ubuntu-26.04]
#
# Flow:
#   1. Check if a usable WSL Linux distribution is already installed.
#   2. If not, attempt to install WSL + the latest Ubuntu LTS release discovered
#      from `wsl --list --online` (e.g. Ubuntu-26.04 today, Ubuntu-28.04 in future,
#      falling back to `Ubuntu`).
#   3. If WSL installation fails, display a clear failure message and exit without
#      attempting exhaustive troubleshooting.
#   4. If WSL is accessible in the current PowerShell session, continue installing
#      frago inside WSL via https://frago.ai/install.sh. If Windows requires a
#      reboot or first-time Ubuntu user setup first, show the exact next command.

param(
    [ValidateSet("auto", "cn", "mirror", "official", "global")]
    [string]$Source = $(if ($env:FRAGO_INSTALL_SOURCE) { $env:FRAGO_INSTALL_SOURCE } else { "auto" }),
    [switch]$NoStart = ($env:FRAGO_NO_START -eq "1"),
    [string]$Distro = $(if ($env:FRAGO_WSL_DISTRO) { $env:FRAGO_WSL_DISTRO } else { "" })
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$env:WSL_UTF8 = "1"

# Ensure TLS 1.2+ is enabled in Windows PowerShell 5.1
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {}

$FragoInstallSh = "https://frago.ai/install.sh"
$FragoWslPs1 = "https://frago.ai/install-wsl.ps1"
$IgnoredDistros = @(
    "docker-desktop",
    "docker-desktop-data",
    "rancher-desktop",
    "rancher-desktop-data",
    "podman-machine-default"
)

function Write-Section {
    param([string]$Title)
    Write-Host ""
    Write-Host "=== $Title ===" -ForegroundColor Cyan
    Write-Host ""
}

function Write-Ok {
    param([string]$Message)
    Write-Host " + $Message" -ForegroundColor Green
}

function Write-Info {
    param([string]$Message)
    Write-Host "   $Message" -ForegroundColor Gray
}

function Write-Warn {
    param([string]$Message)
    Write-Host " ! $Message" -ForegroundColor Yellow
}

function Write-Fail {
    param([string]$Message)
    Write-Host " x $Message" -ForegroundColor Red
}

function Test-IsAdministrator {
    try {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object Security.Principal.WindowsPrincipal($identity)
        return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {
        return $false
    }
}

function Clean-WslLines {
    param([object[]]$RawLines)
    $cleaned = @()
    if (-not $RawLines) { return $cleaned }
    foreach ($item in $RawLines) {
        if ($null -eq $item) { continue }
        $s = [string]$item
        $s = $s.Replace([string][char]0, "").Replace([string][char]0xFEFF, "")
        foreach ($part in ($s -split "`r?`n")) {
            $t = $part.Trim()
            if ($t) { $cleaned += $t }
        }
    }
    return $cleaned
}

function Invoke-WslCapture {
    param([string[]]$Arguments)
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & wsl.exe @Arguments 2>&1
        $code = $LASTEXITCODE
        return [PSCustomObject]@{
            ExitCode = $code
            Lines    = (Clean-WslLines $out)
        }
    } catch {
        return [PSCustomObject]@{
            ExitCode = -1
            Lines    = @($_.Exception.Message)
        }
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

function Get-UbuntuVersionScore {
    param([string]$Name)
    if ($Name -match '^Ubuntu-(\d+)\.(\d+)$') {
        return ([int]$Matches[1] * 100) + [int]$Matches[2]
    }
    if ($Name -eq 'Ubuntu') {
        return 1
    }
    return 0
}

function Get-InstalledUsableDistros {
    $res = Invoke-WslCapture -Arguments @("--list", "--quiet")
    if ($res.ExitCode -ne 0) {
        return @()
    }
    $valid = @()
    foreach ($line in $res.Lines) {
        $name = ($line -replace '^\*\s*', '').Trim()
        if (-not $name) { continue }
        # Skip error banners or localized messages containing whitespace
        if ($name -match '\s') { continue }
        if ($IgnoredDistros -contains $name.ToLowerInvariant()) { continue }
        $valid += $name
    }
    return $valid
}

function Select-BestInstalledDistro {
    param(
        [string[]]$Distros,
        [string]$Preferred
    )
    if (-not $Distros -or $Distros.Count -eq 0) { return $null }
    if ($Preferred) {
        foreach ($d in $Distros) {
            if ($d.Equals($Preferred, [System.StringComparison]::OrdinalIgnoreCase)) {
                return $d
            }
        }
    }
    $ubuntuMatches = @()
    foreach ($d in $Distros) {
        $score = Get-UbuntuVersionScore $d
        if ($score -gt 0) {
            $ubuntuMatches += [PSCustomObject]@{ Name = $d; Score = $score }
        }
    }
    if ($ubuntuMatches.Count -gt 0) {
        return ($ubuntuMatches | Sort-Object -Property Score -Descending | Select-Object -First 1).Name
    }
    return $Distros[0]
}

function Test-WslDistroAccessible {
    param([string]$DistroName)
    $res = Invoke-WslCapture -Arguments @("-d", $DistroName, "--", "true")
    return ($res.ExitCode -eq 0)
}

function Resolve-LatestUbuntuOnline {
    if ($Distro) {
        return $Distro
    }
    $res = Invoke-WslCapture -Arguments @("--list", "--online")
    if ($res.ExitCode -eq 0 -and $res.Lines.Count -gt 0) {
        $candidates = @()
        foreach ($line in $res.Lines) {
            if ($line -match '^(Ubuntu-(\d+)\.(\d+))\b') {
                $name = $Matches[1]
                $major = [int]$Matches[2]
                $minor = [int]$Matches[3]
                # Prefer Ubuntu LTS releases (even-numbered year .04, e.g. 24.04, 26.04, 28.04)
                $isLts = (($major % 2) -eq 0) -and ($minor -eq 4)
                $candidates += [PSCustomObject]@{
                    Name  = $name
                    IsLts = $isLts
                    Score = ($major * 100) + $minor
                }
            }
        }
        $lts = $candidates | Where-Object { $_.IsLts } | Sort-Object -Property Score -Descending
        if ($lts) {
            return ($lts | Select-Object -First 1).Name
        }
        if ($candidates.Count -gt 0) {
            return ($candidates | Sort-Object -Property Score -Descending | Select-Object -First 1).Name
        }
    }
    # Fallback to Microsoft's rolling default Ubuntu LTS alias
    return "Ubuntu"
}

function Show-WslInstallFailed {
    Write-Host ""
    Write-Fail "WSL installation did not succeed. Cannot continue installing frago."
    Write-Info "Please complete WSL setup on Windows first, then re-run this command."
    Write-Host ""
}

function Show-RebootOrInitNextStep {
    param([string]$DistroName)
    Write-Host ""
    Write-Warn "WSL ($DistroName) was installed, but cannot be accessed yet from this PowerShell session."
    Write-Info "A Windows reboot or first-time Ubuntu user setup is usually required."
    Write-Host ""
    Write-Host "Next step (choose one):" -ForegroundColor Cyan
    Write-Host "  1. Restart Windows (if prompted), open $DistroName once to create your Linux user, then re-run in PowerShell:" -ForegroundColor White
    Write-Host "     irm $FragoWslPs1 | iex" -ForegroundColor Green
    Write-Host "  2. Or open your $DistroName terminal directly and run:" -ForegroundColor White
    Write-Host "     curl -fsSL $FragoInstallSh | bash" -ForegroundColor Green
    Write-Host ""
}

function Install-WslAndUbuntu {
    param([string]$TargetDistro)

    Write-Section "Installing WSL ($TargetDistro)"
    if (-not (Test-IsAdministrator)) {
        Write-Warn "Not running as Administrator. First-time WSL installation may require an elevated PowerShell window."
    }
    Write-Info "Attempting to install WSL and distribution: $TargetDistro ..."

    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $installCode = -1
    try {
        & wsl.exe --install -d $TargetDistro --no-launch
        $installCode = $LASTEXITCODE
    } catch {
        $installCode = -1
    } finally {
        $ErrorActionPreference = $prevPref
    }

    # Older inbox wsl.exe may reject --no-launch; retry once without it only if unsupported
    if ($installCode -ne 0 -and $installCode -ne 3010) {
        $probeHelp = Invoke-WslCapture -Arguments @("--help")
        $helpText = ($probeHelp.Lines -join "`n")
        if ($helpText -and ($helpText -notmatch '--no-launch')) {
            Write-Info "Current wsl.exe does not support --no-launch; retrying with standard flags..."
            $prevPref = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            try {
                & wsl.exe --install -d $TargetDistro
                $installCode = $LASTEXITCODE
            } catch {
                $installCode = -1
            } finally {
                $ErrorActionPreference = $prevPref
            }
        }
    }

    # 3010 = ERROR_SUCCESS_REBOOT_REQUIRED
    if ($installCode -eq 3010) {
        Write-Ok "WSL installation completed and requires a Windows reboot ($TargetDistro)."
        Show-RebootOrInitNextStep -DistroName $TargetDistro
        exit 0
    }

    if ($installCode -ne 0) {
        Show-WslInstallFailed
        exit 1
    }

    Write-Ok "WSL install command completed ($TargetDistro)."
}

function Invoke-FragoInstallInWsl {
    param([string]$DistroName)

    Write-Section "Installing frago inside WSL ($DistroName)"

    $shArgs = @()
    if ($Source -eq "cn" -or $Source -eq "mirror") {
        $shArgs += "--cn"
    } elseif ($Source -eq "official" -or $Source -eq "global") {
        $shArgs += "--official"
    }
    if ($NoStart) {
        $shArgs += "--no-start"
    }

    $fetchExpr = "(command -v curl >/dev/null 2>&1 && curl -fsSL $FragoInstallSh || wget -qO- $FragoInstallSh)"
    if ($shArgs.Count -gt 0) {
        $argStr = $shArgs -join " "
        $linuxCmd = "$fetchExpr | bash -s -- $argStr"
    } else {
        $linuxCmd = "$fetchExpr | bash"
    }

    Write-Info "Running frago installer in WSL ($DistroName) from this PowerShell session..."

    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $exitCode = -1
    try {
        & wsl.exe -d $DistroName -- bash -lc $linuxCmd
        $exitCode = $LASTEXITCODE
    } catch {
        $exitCode = -1
    } finally {
        $ErrorActionPreference = $prevPref
    }

    if ($exitCode -ne 0) {
        Write-Fail "frago installation inside WSL ($DistroName) failed (exit code $exitCode)."
        exit $exitCode
    }

    Write-Ok "frago installed inside WSL ($DistroName)."
    if (-not $NoStart) {
        Write-Info "Open http://127.0.0.1:8093 in your Windows browser."
    }
}

# ===============================================================================
# Main
# ===============================================================================

Write-Section "Checking WSL Environment"

$wslCmd = Get-Command wsl.exe -ErrorAction SilentlyContinue
if (-not $wslCmd) {
    Show-WslInstallFailed
    exit 1
}

$installed = Get-InstalledUsableDistros
$selectedDistro = Select-BestInstalledDistro -Distros $installed -Preferred $Distro

if ($selectedDistro -and (Test-WslDistroAccessible -DistroName $selectedDistro)) {
    Write-Ok "Found usable WSL distribution: $selectedDistro"
    Invoke-FragoInstallInWsl -DistroName $selectedDistro
    exit 0
}

if ($selectedDistro) {
    Write-Warn "Found registered distribution ($selectedDistro), but it is not accessible yet. Attempting WSL setup..."
}

$targetDistro = Resolve-LatestUbuntuOnline
Write-Info "Target Ubuntu distribution: $targetDistro"

Install-WslAndUbuntu -TargetDistro $targetDistro

# Re-check whether the newly installed distro is immediately accessible in this same PowerShell session
$postDistros = Get-InstalledUsableDistros
$readyDistro = Select-BestInstalledDistro -Distros $postDistros -Preferred $targetDistro
if (-not $readyDistro) {
    $readyDistro = $targetDistro
}

if (-not (Test-WslDistroAccessible -DistroName $readyDistro)) {
    Show-RebootOrInitNextStep -DistroName $readyDistro
    exit 0
}

# Guard against installing under root before Ubuntu's first-time user account exists
$uidProbe = Invoke-WslCapture -Arguments @("-d", $readyDistro, "--", "sh", "-c", "id -u")
$uidText = if ($uidProbe.Lines.Count -gt 0) { $uidProbe.Lines[0].Trim() } else { "" }
if ($uidProbe.ExitCode -eq 0 -and $uidText -eq "0") {
    $homeProbe = Invoke-WslCapture -Arguments @("-d", $readyDistro, "--", "sh", "-c", "ls -1 /home 2>/dev/null | head -n 1")
    $hasNormalUser = ($homeProbe.ExitCode -eq 0 -and $homeProbe.Lines.Count -gt 0 -and $homeProbe.Lines[0].Trim())
    if (-not $hasNormalUser) {
        Write-Info "First-time setup for $readyDistro: please create your Linux username/password, then type 'exit' to continue installing frago..."
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & wsl.exe -d $readyDistro
        } finally {
            $ErrorActionPreference = $prevPref
        }
        if (-not (Test-WslDistroAccessible -DistroName $readyDistro)) {
            Show-RebootOrInitNextStep -DistroName $readyDistro
            exit 0
        }
    }
}

Write-Ok "WSL ($readyDistro) is accessible in this PowerShell session. Continuing frago installation..."
Invoke-FragoInstallInWsl -DistroName $readyDistro
