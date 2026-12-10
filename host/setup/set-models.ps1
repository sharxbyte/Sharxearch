<#
.SYNOPSIS
  Chooses which LM Studio models Sharxearch uses, then restarts the search server. Give the names LM Studio shows
  (lms ls). Leave one out to keep it as it is.
    -Small   reads questions, broadens searches, checks pages, writes short answers and solves word problems
    -Large   chat, filtering and sorting results, reading images, questions about your files
.EXAMPLE
  .\host\setup\set-models.ps1 -Small qwen/qwen3-4b-2507 -Large qwen/qwen3-vl-8b
#>
param([string]$Small, [string]$Large, [string]$Distro = 'sharxearch',
      [string]$AppHome = (Join-Path $env:LOCALAPPDATA 'Sharxearch'))
$ErrorActionPreference = 'Stop'
$pairs = [ordered]@{ SHARXEARCH_EXPAND_MODEL = $Small; SHARXEARCH_ASSIST_MODEL = $Large }
$lines = @('set -e', 'f=/etc/sharxearch/orchestrator.env', 'touch $f; chmod 600 $f')
foreach ($k in $pairs.Keys) {
    $v = $pairs[$k]
    if (-not $v) { continue }
    if ($v -notmatch '^[\w./@:-]+$') { throw "unexpected characters in model name: $v" }
    $lines += "sed -i '/^$k=/d' `$f", "echo '$k=$v' >> `$f"
}
if ($lines.Count -eq 3) { throw 'Give -Small, -Large or both.' }
$lines += 'systemctl restart sharxearch-orchestrator'
($lines -join "`n") + "`n" | & wsl.exe -d $Distro -u root -- sh -c "tr -d '\r' | sh"
if ($LASTEXITCODE) { throw 'could not save the models in the search VM' }

$cfgPath = Join-Path $AppHome 'agent.json'
if ($Large -and (Test-Path -LiteralPath $cfgPath)) {
    $c = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $c | Add-Member -NotePropertyName pc_model -NotePropertyValue $Large -Force
    [IO.File]::WriteAllText($cfgPath, ($c | ConvertTo-Json -Depth 5), (New-Object Text.UTF8Encoding $false))
    Write-Host 'File questions use the new model after the next logon (or restart the "Sharxearch Wake Agent" task).'
}
Write-Host 'Models saved.'
