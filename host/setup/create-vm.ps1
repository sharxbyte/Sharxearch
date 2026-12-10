<#
.SYNOPSIS
  Creates the Sharxearch WSL2 distro (Debian) and tunes WSL for
  on-demand resource use. No admin rights needed.
#>
param(
    [string]$Distro = "sharxearch",
    [string]$Location = (Join-Path $env:LOCALAPPDATA "Sharxearch\vm"),
    [string]$Image = "Debian"
)
$ErrorActionPreference = "Stop"

function Get-WslList([switch]$Running) {
    $a = @("--list", "--quiet"); if ($Running) { $a += "--running" }
    $old = [Console]::OutputEncoding; [Console]::OutputEncoding = [Text.Encoding]::Unicode
    try { (& wsl.exe @a) | ForEach-Object { $_.Trim([char]0).Trim() } | Where-Object { $_ } } finally { [Console]::OutputEncoding = $old }
}

# ---- .wslconfig: global WSL settings (these also apply to your other distros)
$cfgPath = Join-Path $env:USERPROFILE ".wslconfig"
if ((Test-Path $cfgPath) -and -not (Test-Path "$cfgPath.before-sharxearch")) { Copy-Item $cfgPath "$cfgPath.before-sharxearch" }
$want = [ordered]@{
    "wsl2.networkingMode"            = "mirrored"   # VM's 127.0.0.1 == host's 127.0.0.1 (LM Studio, tailscale serve)
    "wsl2.vmIdleTimeout"             = "60000"      # stop the whole WSL VM 60 s after the last distro stops
    "experimental.autoMemoryReclaim" = "dropCache"  # hand cached RAM back to Windows when idle
    "experimental.sparseVhd"         = "true"       # virtual disk shrinks when files are deleted
}
$lines = New-Object 'System.Collections.Generic.List[string]'
if (Test-Path $cfgPath) { foreach ($l in @(Get-Content $cfgPath)) { $lines.Add([string]$l) } }
# drop any of our keys from wrong sections, then (re)insert under the right one
$section = ""; $keep = New-Object 'System.Collections.Generic.List[string]'
$ourKeys = $want.Keys | ForEach-Object { $_.Split(".")[1] }
foreach ($l in $lines) {
    if ($l -match '^\s*\[(.+)\]') { $section = $Matches[1].ToLower() }
    elseif ($l -match '^\s*(\w+)\s*=' -and $ourKeys -contains $Matches[1]) { continue }
    $keep.Add($l)
}
$lines = $keep
foreach ($full in $want.Keys) {
    $sec, $k = $full.Split(".")
    $idx = -1
    for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i] -match "^\s*\[$sec\]") { $idx = $i } }
    if ($idx -lt 0) { $lines.Add("[$sec]"); $idx = $lines.Count - 1 }
    $lines.Insert($idx + 1, "$k=$($want[$full])")
}
Set-Content -Path $cfgPath -Value $lines -Encoding ascii
Write-Host "Updated $cfgPath"

# ---- distro
if ((Get-WslList) -contains $Distro) {
    Write-Host "Distro '$Distro' already exists."
} else {
    New-Item -ItemType Directory -Force $Location | Out-Null
    Write-Host "Installing $Image as '$Distro' into $Location ..."
    & wsl.exe --install $Image --name $Distro --location $Location --no-launch
    if ($LASTEXITCODE -ne 0) { throw "wsl --install failed ($LASTEXITCODE)" }
}

# .wslconfig changes need the WSL VM restarted; only do it if nothing else is running.
$running = Get-WslList -Running
if ($running) { Write-Host "Running distros: $($running -join ', '). Run 'wsl --shutdown' later to apply .wslconfig." }
else { & wsl.exe --shutdown }

& (Join-Path $PSScriptRoot "deploy-server.ps1") -Distro $Distro


