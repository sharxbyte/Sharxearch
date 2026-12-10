<#
.SYNOPSIS
  Copies server/ into the distro and runs bootstrap.sh. The distro has no access to Windows
  drives (automount disabled), so the source is streamed in as a tar archive.
#>
param([string]$Distro = "sharxearch", [switch]$Restart)
$ErrorActionPreference = "Stop"
$server = (Resolve-Path (Join-Path $PSScriptRoot "..\..\server")).Path

# cmd.exe pipes are binary-safe; PowerShell 5.1 pipes are not.
$tar = "$env:SystemRoot\System32\tar.exe"
cmd /c "`"$tar`" -cf - --exclude=__pycache__ -C `"$server`" . | wsl.exe -d $Distro -u root -- sh -c `"rm -rf /opt/sharxearch/src && mkdir -p /opt/sharxearch/src && tar -xf - -C /opt/sharxearch/src`""
if ($LASTEXITCODE -ne 0) { throw "copy into distro failed" }

& wsl.exe -d $Distro -u root -- bash /opt/sharxearch/src/bootstrap.sh
if ($LASTEXITCODE -ne 0) { throw "bootstrap failed" }

if ($Restart) {
    & wsl.exe --terminate $Distro
    Write-Host "Distro restarted; services start on next wake."
}
