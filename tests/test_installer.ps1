<#
  Checks that every script parses in Windows PowerShell, then runs the installer's elevated step for real and undoes it.
  Changes machine settings for a moment, so it only does the second part on a CI runner.
#>
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$bad = 0
Get-ChildItem $root -Recurse -Filter *.ps1 | ForEach-Object {
    $err = $null
    [void][Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$null, [ref]$err)
    foreach ($e in $err) { $bad++; Write-Host "$($_.Name):$($e.Extent.StartLineNumber) $($e.Message)" }
}
if ($bad) { exit 1 }
Write-Host 'PASS every script parses'
if (-not $env:CI) { Write-Host 'SKIP elevated step (CI only)'; exit 0 }

$installer = Join-Path $root 'install.ps1'
$state = Join-Path $env:TEMP 'sharxearch-ci.json'
$utf8 = New-Object System.Text.UTF8Encoding $false
function Invoke-Phase($obj) {
    [IO.File]::WriteAllText($state, ($obj | ConvertTo-Json -Depth 8), $utf8)
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $installer -Phase elevated -StateFile $state
    return Get-Content "$state.result.json" -Raw | ConvertFrom-Json
}
function Assert($label, $ok) { if ($ok) { Write-Host "PASS $label" } else { Write-Host "FAIL $label"; $script:bad++ } }
function Get-Rules { @(Get-NetFirewallRule -DisplayName 'Sharxearch*' -ErrorAction SilentlyContinue).Count }
function Get-Ports { (& netsh int ipv4 show excludedportrange protocol=tcp) -join "`n" -match '38470\s+38499' }

$r = Invoke-Phase @{ tasks = 'devmode', 'longpaths', 'ports', 'firewall'; pythonw = 'C:\Windows\pythonw.exe'; dns = $true
                     setup = (Join-Path $root 'host\setup'); home = $env:TEMP; sid = 'S-1-5-32-544' }
$r.failed | ForEach-Object { Write-Host "  $_" }
Assert 'elevated step reports no failures' (-not @($r.failed).Count)
Assert 'six firewall rules' ((Get-Rules) -eq 6)
Assert 'agent rule is limited to tailnet addresses' ((Get-NetFirewallRule -DisplayName 'Sharxearch Wake Agent' | Get-NetFirewallAddressFilter).RemoteAddress -match '^100\.64\.0\.0')
Assert 'ports reserved' (Get-Ports)
$u = Invoke-Phase @{ tasks = @('undo'); undo = @($r.done | ForEach-Object { $_.undo }); home = $env:TEMP; setup = (Join-Path $root 'host\setup') }
Assert 'undo reports no failures' (-not @($u.failed).Count)
Assert 'firewall rules removed' ((Get-Rules) -eq 0)
Assert 'ports released' (-not (Get-Ports))
exit $(if ($bad) { 1 } else { 0 })
