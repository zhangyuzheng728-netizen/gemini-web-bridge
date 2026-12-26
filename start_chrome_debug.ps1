[CmdletBinding()]
param(
    [string]$ProfileDir = "",
    [int]$Port = 9222,
    [string]$ChromePath = "",
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Normalize-WindowsPath {
    param([Parameter(Mandatory = $true)][string]$PathValue)

    $expanded = [System.Environment]::ExpandEnvironmentVariables($PathValue.Trim())
    $full = [System.IO.Path]::GetFullPath($expanded)
    return $full.TrimEnd('\', '/').ToLowerInvariant()
}

function Test-IsSubPathOrEqual {
    param(
        [Parameter(Mandatory = $true)][string]$CandidateNorm,
        [Parameter(Mandatory = $true)][string]$BaseNorm
    )

    if ($CandidateNorm -eq $BaseNorm) {
        return $true
    }
    return $CandidateNorm.StartsWith($BaseNorm + "\")
}

function Get-ChromeCandidates {
    $candidates = New-Object System.Collections.Generic.List[string]
    $roots = @(
        $env:ProgramFiles,
        ${env:ProgramFiles(x86)},
        $env:LOCALAPPDATA
    )

    foreach ($root in $roots) {
        if ([string]::IsNullOrWhiteSpace($root)) {
            continue
        }
        $candidate = Join-Path $root "Google\Chrome\Application\chrome.exe"
        if (-not $candidates.Contains($candidate)) {
            $candidates.Add($candidate)
        }
    }
    return $candidates.ToArray()
}

function Resolve-ChromeExecutable {
    param([string]$ExplicitPath)

    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (-not (Test-Path -LiteralPath $ExplicitPath -PathType Leaf)) {
            throw "Chrome executable not found: $ExplicitPath"
        }
        return [System.IO.Path]::GetFullPath($ExplicitPath)
    }

    foreach ($candidate in (Get-ChromeCandidates)) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return [System.IO.Path]::GetFullPath($candidate)
        }
    }

    throw "Unable to locate chrome.exe in ProgramFiles, ProgramFiles(x86), or LOCALAPPDATA. Pass -ChromePath explicitly."
}

function Assert-DedicatedProfileDir {
    param([Parameter(Mandatory = $true)][string]$TargetProfileDir)

    if ([string]::IsNullOrWhiteSpace($TargetProfileDir)) {
        throw "ProfileDir must not be empty."
    }

    $candidateNorm = Normalize-WindowsPath -PathValue $TargetProfileDir
    $localAppData = $env:LOCALAPPDATA
    if (-not [string]::IsNullOrWhiteSpace($localAppData)) {
        $forbiddenRelatives = @(
            "Google\Chrome\User Data",
            "Microsoft\Edge\User Data",
            "Chromium\User Data"
        )
        foreach ($rel in $forbiddenRelatives) {
            $forbiddenNorm = Normalize-WindowsPath -PathValue (Join-Path $localAppData $rel)
            if (Test-IsSubPathOrEqual -CandidateNorm $candidateNorm -BaseNorm $forbiddenNorm) {
                throw "Refusing to use daily browser default profile directory: $TargetProfileDir"
            }
        }
    }

    return [System.IO.Path]::GetFullPath([System.Environment]::ExpandEnvironmentVariables($TargetProfileDir.Trim()))
}

if ($Port -lt 1 -or $Port -gt 65535) {
    throw "Port must be between 1 and 65535 (got $Port)."
}

if ([string]::IsNullOrWhiteSpace($ProfileDir)) {
    $ProfileDir = Join-Path $PSScriptRoot "chrome_profile"
}
$resolvedProfileDir = Assert-DedicatedProfileDir -TargetProfileDir $ProfileDir
$chromeExecutable = Resolve-ChromeExecutable -ExplicitPath $ChromePath

$launchArgs = @(
    "--remote-debugging-port=$Port",
    "--remote-debugging-address=127.0.0.1",
    "--user-data-dir=`"$resolvedProfileDir`"",
    "--no-first-run",
    "https://gemini.google.com/app"
)

if ($DryRun) {
    Write-Output "DRY_RUN: Chrome would be launched with:"
    Write-Output "  Executable : $chromeExecutable"
    Write-Output "  ProfileDir : $resolvedProfileDir"
    Write-Output "  Port       : $Port"
    Write-Output "  CDP URL    : http://127.0.0.1:$Port"
    Write-Output "  Arguments  : $($launchArgs -join ' ')"
    exit 0
}

if (-not (Test-Path -LiteralPath $resolvedProfileDir -PathType Container)) {
    New-Item -ItemType Directory -Path $resolvedProfileDir -Force | Out-Null
}

Start-Process -FilePath $chromeExecutable -ArgumentList $launchArgs
Write-Output "Started Chrome debug instance on http://127.0.0.1:$Port (ProfileDir: $resolvedProfileDir)"
