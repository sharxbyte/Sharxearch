<#
.SYNOPSIS
  Signs this PC in to Tailscale (if needed) and publishes the search engine to your tailnet only
  (tailscale serve, never funnel) on a dedicated HTTPS port. install.ps1 runs this for you.
  For the https address, turn on MagicDNS and HTTPS certificates in the Tailscale admin console.
  The plain address (http://<tailscale IP>:38473/) is served by the wake agent itself and needs neither; traffic on
  it is still encrypted, by Tailscale.
#>
param([int]$HttpsPort = 8443, [int]$LocalPort = 38471)
$ErrorActionPreference = 'Stop'
$ts = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
if (-not (Test-Path -LiteralPath $ts)) { throw 'Tailscale is not installed (winget install Tailscale.Tailscale).' }

$ErrorActionPreference = 'Continue'            # tailscale writes ordinary messages to stderr
& $ts status 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Sign in to Tailscale in the browser window that opens...'
    & $ts up
    if ($LASTEXITCODE -ne 0) { throw 'Tailscale sign-in did not finish.' }
}
$ip = (& $ts ip -4 2>$null) | Select-Object -First 1
Write-Host "Address without DNS (tailnet only): http://${ip}:38473/"

$st = (& $ts status --json 2>$null) -join "`n" | ConvertFrom-Json
if (-not $st.CertDomains) { throw 'For the https address, turn on HTTPS certificates in the Tailscale admin console (DNS page).' }
& $ts serve --bg --https=$HttpsPort "http://127.0.0.1:$LocalPort" | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'tailscale serve failed.' }
Write-Host "Search address (tailnet only): https://$($st.Self.DNSName.TrimEnd('.')):$HttpsPort/"
