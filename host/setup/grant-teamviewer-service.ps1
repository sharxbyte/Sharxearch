<#
.SYNOPSIS
  WakeRemote phase 2: lets YOUR user account start/stop/query the TeamViewer service (and
  nothing else), so the non-admin wake agent can bring TeamViewer back even if its service was
  stopped. Run once from an elevated PowerShell. -Undo restores the original permissions.

  Adds one ACE to the service's DACL:  (A;;RPWPLC;;;<your SID>)
    RP = start, WP = stop, LC = query status. No config change, no delete, no other services.
  The original SDDL is saved first to %LOCALAPPDATA%\Sharxearch\teamviewer-service.sddl.bak.
#>
param([switch]$Undo, [string]$Service = "TeamViewer",
      [string]$Sid, [string]$BackupDir)          # set by install.ps1, in case another admin account approves the prompt
$ErrorActionPreference = "Stop"
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Run this from an elevated PowerShell (or: sudo powershell -File `"$PSCommandPath`")." }

if (-not $BackupDir) { $BackupDir = Join-Path $env:LOCALAPPDATA "Sharxearch" }
$backup = Join-Path $BackupDir "teamviewer-service.sddl.bak"
$current = ((sc.exe sdshow $Service) -join "").Trim()
if ($LASTEXITCODE -ne 0 -or -not $current.StartsWith("D:")) { throw "Couldn't read permissions of service '$Service': $current" }

if ($Undo) {
    if (-not (Test-Path $backup)) { throw "No backup at $backup; nothing to undo." }
    $orig = (Get-Content $backup -Raw).Trim()
    sc.exe sdset $Service $orig | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "sc sdset failed" }
    Remove-Item $backup
    Write-Host "Restored the original $Service service permissions."
    return
}

if (-not $Sid) { $Sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
if ($Sid -notmatch '^S-1-[\d-]+$') { throw 'not a user SID' }
$ace = "(A;;RPWPLC;;;$sid)"
if ($current.Contains($ace)) { Write-Host "Already granted ($ace)."; return }
if (-not (Test-Path $backup)) {
    New-Item -ItemType Directory -Force (Split-Path $backup) | Out-Null
    [IO.File]::WriteAllText($backup, $current)
}
# the DACL ("D:...") comes first; insert our ACE at its end, before any SACL ("S:...")
$i = $current.IndexOf("S:")
$new = if ($i -ge 0) { $current.Substring(0, $i) + $ace + $current.Substring($i) } else { $current + $ace }
sc.exe sdset $Service $new | Out-Null
if ($LASTEXITCODE -ne 0) { throw "sc sdset failed; permissions unchanged" }
Write-Host "Granted start/stop/query on the $Service service to $sid."
Write-Host "Backup of the original permissions: $backup  (undo with -Undo)"
