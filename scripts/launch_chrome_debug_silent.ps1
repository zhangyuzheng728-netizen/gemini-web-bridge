[CmdletBinding()]
param(
    [int]$Port = 9222,
    [string]$ProfileDir = "",
    [int]$ProbeTimeoutMs = 1500
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Port -lt 1 -or $Port -gt 65535) {
    throw "Port must be between 1 and 65535 (got $Port)."
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($ProfileDir)) {
    $ProfileDir = Join-Path $RepoRoot "chrome_profile"
}

$client = New-Object System.Net.Sockets.TcpClient
$iar = $null
try {
    $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
    if ($iar.AsyncWaitHandle.WaitOne($ProbeTimeoutMs, $false)) {
        $client.EndConnect($iar)
        if ($client.Connected) {
            exit 0
        }
    }
} catch {
    # Port not listening yet; proceed to launch.
} finally {
    if ($null -ne $iar -and $null -ne $iar.AsyncWaitHandle) {
        $iar.AsyncWaitHandle.Close()
    }
    $client.Close()
}

$StartScript = Join-Path $RepoRoot "start_chrome_debug.ps1"
if (-not (Test-Path -LiteralPath $StartScript -PathType Leaf)) {
    throw "Missing start_chrome_debug.ps1: $StartScript"
}

$global:LASTEXITCODE = 0
$dryRunLines = & $StartScript -ProfileDir $ProfileDir -Port $Port -DryRun
if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
    throw "start_chrome_debug.ps1 -DryRun failed with exit code $LASTEXITCODE"
}

$chromeExe = ""
$resolvedProfileDir = ""
foreach ($line in @($dryRunLines)) {
    $text = [string]$line
    if ($text -match '^\s*Executable\s*:\s*(.+?)\s*$') {
        $chromeExe = $Matches[1]
    } elseif ($text -match '^\s*ProfileDir\s*:\s*(.+?)\s*$') {
        $resolvedProfileDir = $Matches[1]
    }
}

if ([string]::IsNullOrWhiteSpace($chromeExe) -or -not (Test-Path -LiteralPath $chromeExe -PathType Leaf)) {
    throw "Failed to resolve valid chrome.exe from start_chrome_debug.ps1 -DryRun."
}
if ([string]::IsNullOrWhiteSpace($resolvedProfileDir)) {
    throw "Failed to resolve ProfileDir from start_chrome_debug.ps1 -DryRun."
}

if (-not (Test-Path -LiteralPath $resolvedProfileDir -PathType Container)) {
    New-Item -ItemType Directory -Path $resolvedProfileDir -Force | Out-Null
}

$launchArgs = @(
    "--remote-debugging-port=$Port",
    "--remote-debugging-address=127.0.0.1",
    "--user-data-dir=`"$resolvedProfileDir`"",
    "--no-first-run",
    "--no-default-browser-check",
    "--start-minimized",
    "https://gemini.google.com/app"
)

Start-Process -FilePath $chromeExe -ArgumentList $launchArgs -WindowStyle Minimized | Out-Null
exit 0
