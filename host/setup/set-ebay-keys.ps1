<#
.SYNOPSIS
  Stores eBay Browse API keys (Production App ID + Cert ID from developer.ebay.com) for the
  Shopping tab, then restarts the orchestrator. Keys are written only inside the search VM
  (/etc/sharxearch/orchestrator.env, mode 600) and never echoed.
#>
param([string]$Distro = "sharxearch")
$ErrorActionPreference = "Stop"
$id = Read-Host "eBay Production App ID (Client ID)"
$sec = Read-Host "eBay Production Cert ID (Client Secret)" -AsSecureString
$secret = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
if ($id -notmatch '^[\w.-]+$' -or $secret -notmatch '^[\w.-]+$') { throw "unexpected characters in key" }
$script = @"
set -e
f=/etc/sharxearch/orchestrator.env
touch `$f; chmod 600 `$f
grep -v '^SHARXEARCH_EBAY_' `$f > `$f.new || true
printf 'SHARXEARCH_EBAY_CLIENT_ID=%s\nSHARXEARCH_EBAY_CLIENT_SECRET=%s\n' '$id' '$secret' >> `$f.new
mv `$f.new `$f; chmod 600 `$f
systemctl restart sharxearch-orchestrator
"@
$script -replace "`r", "" | wsl.exe -d $Distro -u root -- bash
Write-Host "eBay keys saved; the Shopping tab now uses the eBay Browse API."
