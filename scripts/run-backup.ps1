#Requires -Version 5.1
<#
.SYNOPSIS
    Runs backup_tool via uv with UTF-8 encoding and rotating log output.
.EXAMPLE
    .\scripts\run-backup.ps1 -DryRun
    .\scripts\run-backup.ps1 -ConfigPath D:\Code\backup-tool\backup.toml -Job documents
#>
[CmdletBinding()]
param(
    [string]$ConfigPath = "",
    [string[]]$Job = @(),
    [switch]$DryRun,
    [switch]$Force,
    [switch]$VerboseOutput,
    [switch]$Quiet,
    [int]$MaxLogMB = 5
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $RepoRoot "backup.toml"
}

$LogDir = Join-Path $RepoRoot "logs"
if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}
$LogFile = Join-Path $LogDir "backup.log"

# Rotate log if larger than MaxLogMB
if (Test-Path -LiteralPath $LogFile) {
    $SizeMB = (Get-Item -LiteralPath $LogFile).Length / 1MB
    if ($SizeMB -ge $MaxLogMB) {
        $ArchiveLog = Join-Path $LogDir "backup.log.1"
        if (Test-Path -LiteralPath $ArchiveLog) {
            Remove-Item -LiteralPath $ArchiveLog -Force
        }
        Move-Item -LiteralPath $LogFile -Destination $ArchiveLog -Force
    }
}

# Resolve uv executable (PATH plus common per-user install locations for Task Scheduler)
function Find-Uv {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\uv.exe"),
        (Join-Path $env:USERPROFILE ".local\bin\uv.exe"),
        (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe")
    )
    foreach ($path in $candidates) {
        if ($path -and (Test-Path -LiteralPath $path)) { return $path }
    }
    $wingetPkgs = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
    if (Test-Path -LiteralPath $wingetPkgs) {
        $found = Get-ChildItem -Path $wingetPkgs -Filter "uv.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    return $null
}

$UvExe = Find-Uv
if (-not $UvExe) {
    $msg = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [ERROR] Could not locate uv.exe on PATH or standard install folders."
    Add-Content -LiteralPath $LogFile -Value $msg -Encoding UTF8
    Write-Error $msg
    exit 2
}

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$PyArgs = @("run", (Join-Path $RepoRoot "backup.py"), "--config", $ConfigPath)
foreach ($j in $Job) {
    $PyArgs += @("--job", $j)
}
if ($DryRun) { $PyArgs += "--dry-run" }
if ($Force) { $PyArgs += "--force" }
if ($VerboseOutput) { $PyArgs += "--verbose" }
if ($Quiet) { $PyArgs += "--quiet" }

$StartLine = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [INFO] Starting backup_tool ($ConfigPath)"
Add-Content -LiteralPath $LogFile -Value $StartLine -Encoding UTF8

Push-Location $RepoRoot
$PrevEAP = $ErrorActionPreference
try {
    # Keep stderr output from uv from turning into a terminating error on PS 5.1,
    # and append UTF-8 consistently (PS 5.1 Tee-Object writes UTF-16LE).
    $ErrorActionPreference = "Continue"
    & $UvExe @PyArgs 2>&1 | ForEach-Object {
        $line = "$_"
        Write-Output $line
        Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8
    }
    $ExitCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $PrevEAP
    Pop-Location
}

$EndLine = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [INFO] Finished backup_tool with exit code $ExitCode"
Add-Content -LiteralPath $LogFile -Value $EndLine -Encoding UTF8
exit $ExitCode
