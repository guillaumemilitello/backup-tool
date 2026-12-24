#Requires -Version 5.1
<#
.SYNOPSIS
    Unregisters the backup_tool Windows Task Scheduler task.
.EXAMPLE
    .\scripts\uninstall-schedule.ps1
#>
[CmdletBinding()]
param(
    [string]$TaskName = "BackupTool_AutoBackup"
)

$ErrorActionPreference = "Stop"

$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $Existing) {
    Write-Host "Scheduled task '$TaskName' is not registered." -ForegroundColor Yellow
    exit 0
}

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Removed scheduled task '$TaskName'." -ForegroundColor Green
