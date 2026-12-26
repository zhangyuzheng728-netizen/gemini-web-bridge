param(
    [string]$TaskName = "GeminiChromeDebug9222"
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$WrapperScript = Join-Path $PSScriptRoot "launch_chrome_debug_silent.ps1"

if (-not (Test-Path -LiteralPath $WrapperScript -PathType Leaf)) {
    Write-Host "[ERROR] Missing wrapper script: $WrapperScript" -ForegroundColor Red
    exit 1
}

$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

$Action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$WrapperScript`"" `
    -WorkingDirectory $RepoRoot

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$Trigger.Delay = "PT5S"

$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

$Settings = New-ScheduledTaskSettingsSet `
    -Hidden `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Gemini Chrome CDP 9222 silent idempotent autostart" `
    -Force | Out-Null

Write-Host "[OK] Registered scheduled task '$TaskName' for user '$CurrentUser'." -ForegroundColor Green
Write-Host "     Wrapper: $WrapperScript"
Write-Host "     WorkDir: $RepoRoot"
