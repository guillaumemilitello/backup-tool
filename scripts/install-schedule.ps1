#Requires -Version 5.1
<#
.SYNOPSIS
    Registers a user-level Windows Task Scheduler task to run backup_tool automatically.
.EXAMPLE
    .\scripts\install-schedule.ps1 -Schedule Daily -At "20:00"
    .\scripts\install-schedule.ps1 -Schedule Weekly -DayOfWeek Sunday -At "09:30"
    .\scripts\install-schedule.ps1 -Schedule AtLogon
#>
[CmdletBinding()]
param(
    [string]$ConfigPath = "",
    [ValidateSet("Daily", "Weekly", "AtLogon")]
    [string]$Schedule = "Daily",
    [string]$At = "20:00",
    [ValidateSet("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")]
    [string]$DayOfWeek = "Sunday",
    [string]$TaskName = "BackupTool_AutoBackup"
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $RepoRoot "backup.toml"
}
if (-not (Test-Path -LiteralPath $ConfigPath)) {
    throw "Config file not found: '$ConfigPath'. Run 'uv run backup.py init' first."
}
$ConfigPath = (Resolve-Path -LiteralPath $ConfigPath).Path

$RunScript = Join-Path $PSScriptRoot "run-backup.ps1"
if (-not (Test-Path -LiteralPath $RunScript)) {
    throw "Runner script not found: '$RunScript'."
}

$UvCheck = Get-Command uv -ErrorAction SilentlyContinue
if (-not $UvCheck) {
    Write-Warning "uv was not found on PATH; run-backup.ps1 will search standard per-user install folders."
}

$ActionArgs = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$RunScript`" -ConfigPath `"$ConfigPath`""
$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $ActionArgs -WorkingDirectory $RepoRoot

switch ($Schedule) {
    "Daily" {
        $Trigger = New-ScheduledTaskTrigger -Daily -At $At
    }
    "Weekly" {
        $Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $DayOfWeek -At $At
    }
    "AtLogon" {
        $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    }
}

$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 4)

$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Automated backup_tool run using $ConfigPath" `
    -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName' ($Schedule$(if ($Schedule -ne 'AtLogon') { " at $At" }))." -ForegroundColor Green
Write-Host "Config: $ConfigPath"
Write-Host "Logs:   $(Join-Path $RepoRoot 'logs\backup.log')"
