<#
.SYNOPSIS
  Installs a WireGuard config (from any VPN provider) into the search VM (/etc/sharxearch/vpn.conf, root-only)
  and redeploys so VPN searches are enabled. The file's contents are never printed.
.EXAMPLE
  .\host\setup\install-vpn-config.ps1 -Path "$env:USERPROFILE\Downloads\wireguard.conf"
#>
param([Parameter(Mandatory)][string]$Path, [string]$Distro = "sharxearch", [switch]$DeleteSource)
$ErrorActionPreference = "Stop"
$full = (Resolve-Path $Path).Path
$text = Get-Content $full -Raw
foreach ($need in 'PrivateKey', 'PublicKey', 'Endpoint', 'Address') {
    if ($text -notmatch "(?m)^\s*$need\s*=") { throw "Not a WireGuard config: '$need' missing in $full" }
}
$dns = if ($text -match '(?m)^\s*DNS\s*=\s*(\d+\.\d+\.\d+\.\d+)') { $Matches[1] } else { $null }
Remove-Variable text
$appHome = if ($env:SHARXEARCH_HOME) { $env:SHARXEARCH_HOME } else { Join-Path $env:LOCALAPPDATA 'Sharxearch' }
$agentCfg = Join-Path $appHome 'agent.json'
if ($dns -and (Test-Path -LiteralPath $agentCfg)) {          # "DNS through VPN" uses the provider's resolver
    $c = Get-Content -LiteralPath $agentCfg -Raw -Encoding UTF8 | ConvertFrom-Json
    $c | Add-Member -NotePropertyName dns_vpn_resolver -NotePropertyValue $dns -Force
    [IO.File]::WriteAllText($agentCfg, ($c | ConvertTo-Json -Depth 5), (New-Object Text.UTF8Encoding $false))
}

cmd /c "type `"$full`" | wsl.exe -d $Distro -u root -- sh -c `"umask 077; mkdir -p /etc/sharxearch; tr -d '\r' > /etc/sharxearch/vpn.conf`""
if ($LASTEXITCODE -ne 0) { throw "copy into VM failed" }
Write-Host "Config installed in the VM (root-only)."

& (Join-Path $PSScriptRoot "deploy-server.ps1") -Distro $Distro
& wsl.exe -d $Distro -u root -- sh /opt/sharxearch/vpn/sharxearch-vpn-check.sh

if ($DeleteSource) { Remove-Item $full; Write-Host "Deleted $full" }
else { Write-Host "Tip: the downloaded .conf holds your VPN private key; delete it once this works (or rerun with -DeleteSource)." }
