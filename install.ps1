<#
.SYNOPSIS
  Installs (or removes) Sharxearch: a private search engine in an on-demand WSL2 VM, with optional file search,
  File Optimizer, access from your other devices over Tailscale, a tailnet DNS cache and remote wake.

.DESCRIPTION
  One command, at most one Windows admin (UAC) prompt.
    Phase 0  asks every question up front (or takes the defaults with -Yes)
    Phase 1  ONE elevated step with every admin-level change, and only the ones still needed: WSL, Python, Tailscale,
             reserved ports, firewall rules (Tailscale adapter only), symlinks without admin, long paths,
             permission to start TeamViewer's service
    Phase 2  everything else, as you: the search VM, the wake agent (logon task, hidden, never as SYSTEM), shortcuts
  Re-running repairs or upgrades and keeps your settings, index and VM data. -Uninstall reverts what was changed.

.PARAMETER Parts
  Comma-separated list of optional parts, so the installer doesn't ask about them:
    PcTools      search this PC's files, and the File Optimizer
    Tailscale    reach it from your phone and other devices (your tailnet only)
    Dns          let your tailnet use this PC as a caching, encrypted DNS server (needs Tailscale)
    TeamViewer   let a paired phone start TeamViewer for remote access (needs Tailscale and TeamViewer)
    Desktop      a KDE desktop inside the VM, opened with Remote Desktop
    Models       download the two suggested AI models with LM Studio (about 10 GB)
    LmLogsOff    keep LM Studio from logging prompts, and delete its server logs
  Use 'None' for search only.

.EXAMPLE
  irm https://raw.githubusercontent.com/sharxbyte/Sharxearch/main/install.ps1 | iex
.EXAMPLE
  .\install.ps1 -Parts PcTools,Tailscale -VmDir D:\Sharxearch\vm -IndexDir D:\Sharxearch\index -Yes
.EXAMPLE
  .\install.ps1 -WhatIf          # show every change without making it
.EXAMPLE
  .\install.ps1 -Uninstall       # -DeleteData also removes settings and the file index
#>
[CmdletBinding()]
param(
    [string[]]$Parts,
    [string]$VmDir,
    [string]$IndexDir,
    [string]$VpnConfig,
    [switch]$Yes,
    [switch]$WhatIf,
    [switch]$Uninstall,
    [switch]$DeleteData,
    [switch]$NoStart,
    [string]$AppHome = (Join-Path $env:LOCALAPPDATA 'Sharxearch'),
    [string]$Distro = 'sharxearch',
    [string]$Phase = 'main',
    [string]$StateFile
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Repo = 'sharxbyte/Sharxearch'
# a second copy (-Distro other -AppHome elsewhere) gets its own task and shortcuts, and never touches the first one's
$Suffix = if ($Distro -eq 'sharxearch') { '' } else { " ($Distro)" }
$TaskName = "Sharxearch Wake Agent$Suffix"
$AllParts = 'PcTools', 'Tailscale', 'Dns', 'TeamViewer', 'Desktop', 'Models', 'LmLogsOff'
$SmallModel = 'qwen/qwen3-4b-2507'
$LargeModel = 'qwen/qwen3-vl-8b'
$LogPath = Join-Path $AppHome 'install-log.json'
$Utf8 = New-Object System.Text.UTF8Encoding $false
$TailscaleExe = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
$FirewallRules = 'Sharxearch Wake Agent', 'Sharxearch Wake Agent (block other)', 'Sharxearch Search (tailnet IP)',
                 'Sharxearch Search (tailnet IP, block other)', 'Sharxearch DNS (tailnet, UDP)', 'Sharxearch DNS (tailnet, TCP)'

function Say([string]$msg, [string]$color = 'Gray') { Write-Host $msg -ForegroundColor $color }
function Step([string]$msg) { Write-Host ''; Write-Host "== $msg" -ForegroundColor Cyan }
function Write-Json($obj, [string]$path) {
    $dir = Split-Path $path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    [IO.File]::WriteAllText($path, ($obj | ConvertTo-Json -Depth 8), $Utf8)
}
function Read-Json([string]$path) {
    if (Test-Path -LiteralPath $path) { return (Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json) }
    return $null
}
function Ask([string]$question, [string]$default) {
    if ($Yes) { return $default }
    $a = Read-Host "$question [$default]"
    if ([string]::IsNullOrWhiteSpace($a)) { return $default }
    return $a.Trim().Trim('"')
}
function Confirm-Choice([string]$question, [bool]$default) {
    if ($Yes) { return $default }
    $d = if ($default) { 'Y/n' } else { 'y/N' }
    $a = Read-Host "$question [$d]"
    if ([string]::IsNullOrWhiteSpace($a)) { return $default }
    return $a.Trim().ToLower().StartsWith('y')
}
# Native programs write progress and warnings to stderr; with 'Stop', Windows PowerShell 5.1 would abort on that.
# Run them with 'Continue' and judge success by $LASTEXITCODE.
function Invoke-Native([scriptblock]$Block) {
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Block 2>$null } finally { $ErrorActionPreference = $saved }
}

# ------------------------------------------------------------------ phase 1: elevated (runs in the UAC window)
if ($Phase -eq 'elevated') {
    $state = Read-Json $StateFile
    $script:done = @()
    $script:fail = @()
    function Invoke-Change([string]$name, [scriptblock]$action, $undo) {
        try { & $action; $script:done += [pscustomobject]@{ name = $name; undo = $undo } }
        catch { $script:fail += "$name : $($_.Exception.Message)" }
    }
    function Set-Reg([string]$name, [string]$key, [string]$value) {
        $old = (Get-ItemProperty -Path $key -Name $value -ErrorAction SilentlyContinue).$value
        Invoke-Change $name {
            if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }
            Set-ItemProperty -Path $key -Name $value -Value 1 -Type DWord
        } @{ kind = 'reg'; path = $key; name = $value; old = $old }
    }
    $wingetArgs = @('--silent', '--accept-package-agreements', '--accept-source-agreements', '--disable-interactivity')
    foreach ($t in $state.tasks) {
        switch ($t) {
            'wsl' { Invoke-Change 'Windows Subsystem for Linux' {
                    Invoke-Native { & wsl.exe --install --no-distribution | Out-Null }
                    Invoke-Native { & wsl.exe --update | Out-Null }
                    if ($LASTEXITCODE) { throw "wsl exit code $LASTEXITCODE" } } $null }
            'python' { Invoke-Change 'Install Python 3.12' {
                    Invoke-Native { & winget install -e --id Python.Python.3.12 --scope machine @wingetArgs | Out-Null }
                    if ($LASTEXITCODE) { throw "winget exit code $LASTEXITCODE" } } $null }
            '7zip' { Invoke-Change 'Install 7-Zip' {
                    Invoke-Native { & winget install -e --id 7zip.7zip @wingetArgs | Out-Null }
                    if ($LASTEXITCODE) { throw "winget exit code $LASTEXITCODE" } } $null }
            'tailscale' { Invoke-Change 'Install Tailscale' {
                    Invoke-Native { & winget install -e --id Tailscale.Tailscale @wingetArgs | Out-Null }
                    if ($LASTEXITCODE) { throw "winget exit code $LASTEXITCODE" } } $null }
            'devmode' { Set-Reg 'Developer Mode (symlinks without admin)' 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock' 'AllowDevelopmentWithoutDevLicense' }
            'longpaths' { Set-Reg 'Long paths' 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' 'LongPathsEnabled' }
            'ports' {
                # so Hyper-V / WinNAT never takes one of the host ports
                Invoke-Change 'Reserve ports 38470-38499' {
                    Invoke-Native { & netsh int ipv4 add excludedportrange protocol=tcp startport=38470 numberofports=30 store=persistent | Out-Null }
                    if ($LASTEXITCODE) { throw 'a port in the range is in use or already reserved' }
                } @{ kind = 'ports' }
            }
            'firewall' {
                # open on the Tailscale adapter, for tailnet addresses, for the agent's Python only
                Invoke-Change 'Firewall: agent reachable from your tailnet only' {
                    foreach ($r in $FirewallRules) { Remove-NetFirewallRule -DisplayName $r -ErrorAction SilentlyContinue }
                    $ok = @{ Direction = 'Inbound'; Action = 'Allow'; RemoteAddress = '100.64.0.0/10'; Program = $state.pythonw; Profile = 'Any' }
                    $no = @{ Direction = 'Inbound'; Action = 'Block'; Protocol = 'TCP'; Profile = 'Any'
                             RemoteAddress = @('0.0.0.0-100.63.255.255', '100.128.0.0-255.255.255.255') }
                    if (Get-NetAdapter -Name 'Tailscale' -ErrorAction SilentlyContinue) { $ok.InterfaceAlias = 'Tailscale' }
                    New-NetFirewallRule -DisplayName $FirewallRules[0] -Protocol TCP -LocalPort 38470 @ok | Out-Null
                    New-NetFirewallRule -DisplayName $FirewallRules[1] -LocalPort 38470 @no | Out-Null
                    New-NetFirewallRule -DisplayName $FirewallRules[2] -Protocol TCP -LocalPort 38473 @ok | Out-Null
                    New-NetFirewallRule -DisplayName $FirewallRules[3] -LocalPort 38473 @no | Out-Null
                    if ($state.dns) {
                        New-NetFirewallRule -DisplayName $FirewallRules[4] -Protocol UDP -LocalPort 53 @ok | Out-Null
                        New-NetFirewallRule -DisplayName $FirewallRules[5] -Protocol TCP -LocalPort 53 @ok | Out-Null
                    }
                } @{ kind = 'firewall' }
            }
            'teamviewer' {
                Invoke-Change 'Let your account start and stop the TeamViewer service' {
                    & (Join-Path $state.setup 'grant-teamviewer-service.ps1') -Sid $state.sid -BackupDir $state.home 6>$null
                } @{ kind = 'teamviewer' }
            }
            'undo' {
                foreach ($u in $state.undo) {
                    try {
                        switch ($u.kind) {
                            'reg' {
                                if ($null -eq $u.old) { Remove-ItemProperty -Path $u.path -Name $u.name -ErrorAction SilentlyContinue }
                                else { Set-ItemProperty -Path $u.path -Name $u.name -Value $u.old -Type DWord }
                            }
                            'ports' { Invoke-Native { & netsh int ipv4 delete excludedportrange protocol=tcp startport=38470 numberofports=30 store=persistent | Out-Null } }
                            'firewall' { foreach ($r in $FirewallRules) { Remove-NetFirewallRule -DisplayName $r -ErrorAction SilentlyContinue } }
                            'teamviewer' { & (Join-Path $state.setup 'grant-teamviewer-service.ps1') -Undo -BackupDir $state.home 6>$null }
                        }
                        $script:done += [pscustomobject]@{ name = "Reverted $($u.kind) $($u.name)"; undo = $null }
                    } catch { $script:fail += "undo $($u.kind): $($_.Exception.Message)" }
                }
            }
        }
    }
    Write-Json @{ done = $script:done; failed = $script:fail } ($StateFile + '.result.json')
    exit 0
}

function Invoke-Elevated([hashtable]$state, [string]$self) {
    $sf = Join-Path $env:TEMP ('sharxearch-' + [guid]::NewGuid().ToString('N') + '.json')
    Write-Json $state $sf
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $self), '-Phase', 'elevated', '-StateFile', ('"{0}"' -f $sf))
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    try {
        if ($admin) { Start-Process -FilePath 'powershell.exe' -Wait -WindowStyle Hidden -ArgumentList $argList }
        else {
            Say 'Approve the Windows admin prompt to continue (one prompt for all of the above).' Yellow
            Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList $argList
        }
    } catch { Say 'The admin prompt was declined: skipping the admin-level steps.' Yellow; return $null }
    $res = Read-Json ($sf + '.result.json')
    Remove-Item -LiteralPath $sf, ($sf + '.result.json') -ErrorAction SilentlyContinue
    return $res
}

# ------------------------------------------------------------------ helpers
function Get-Source {
    if ($PSScriptRoot -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'server\bootstrap.sh'))) { return $PSScriptRoot }
    Step 'Downloading Sharxearch'
    $zip = Join-Path $env:TEMP 'sharxearch.zip'
    $dest = Join-Path $env:TEMP 'sharxearch-src'
    Invoke-WebRequest -Uri "https://github.com/$Repo/archive/refs/heads/main.zip" -OutFile $zip -UseBasicParsing
    if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force }
    Expand-Archive -LiteralPath $zip -DestinationPath $dest -Force
    Remove-Item -LiteralPath $zip -Force
    return (Get-ChildItem -LiteralPath $dest -Directory | Select-Object -First 1).FullName
}

function Find-Python {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        foreach ($v in '3.13', '3.12', '3.11', '3.10') {
            $p = Invoke-Native { & py.exe "-$v" -c 'import sys; print(sys.executable)' }
            if ($LASTEXITCODE -eq 0 -and $p) { return $p.Trim() }
        }
    }
    foreach ($c in @(Get-Command python.exe -All -ErrorAction SilentlyContinue)) {
        if ($c.Source -like '*\WindowsApps\*') { continue }        # the Store stub, not a real Python
        $v = Invoke-Native { & $c.Source -c 'import sys; print(sys.version_info[0] * 100 + sys.version_info[1])' }
        if ($LASTEXITCODE -eq 0 -and [int]$v -ge 310) { return $c.Source }
    }
    return $null
}

# A venv's pythonw.exe only starts the real one, so firewall rules have to name the real one.
function Get-BasePythonw([string]$python) {
    $base = Invoke-Native { & $python -c 'import sys; print(sys.base_prefix)' }
    return (Join-Path $base.Trim() 'pythonw.exe')
}

function Get-WslText([string[]]$WslArgs) {
    $env:WSL_UTF8 = '1'
    try { return ((Invoke-Native { & wsl.exe @WslArgs }) -join "`n") } finally { Remove-Item Env:WSL_UTF8 -ErrorAction SilentlyContinue }
}
function Test-Wsl {
    if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) { return $false }
    $vmp = Get-CimInstance Win32_OptionalFeature -Filter "Name='VirtualMachinePlatform'" -ErrorAction SilentlyContinue
    if (-not $vmp -or $vmp.InstallState -ne 1) { return $false }
    # 2.4.4 is the first version that can install a distro under its own name and folder
    if ((Get-WslText @('--version')) -match '(\d+\.\d+\.\d+)') { return ([version]$Matches[1] -ge [version]'2.4.4') }
    return $false
}
function Test-Distro { return (((Get-WslText @('--list', '--quiet')) -split "`n" | ForEach-Object { $_.Trim() }) -contains $Distro) }

function Get-RoomyFolder([string]$name) {
    $sys = $env:SystemDrive.ToUpper()
    $pick = Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | Where-Object { $_.Size -gt 8GB -and $_.FreeSpace -gt 20GB -and $_.DeviceID.ToUpper() -ne $sys } |
        Sort-Object FreeSpace -Descending | Select-Object -First 1
    if ($pick) { return (Join-Path ($pick.DeviceID + '\') "Sharxearch\$name") }
    return (Join-Path $AppHome $name)
}

function Get-Browser {
    foreach ($p in @("$env:LOCALAPPDATA\Chromium\Application\chrome.exe", "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
                     "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe", "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
                     "$env:ProgramFiles\BraveSoftware\Brave-Browser\Application\brave.exe",
                     "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe", "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe")) {
        if (Test-Path -LiteralPath $p) { return $p }
    }
    return $null
}

function Stop-Agent {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Stop-ScheduledTask -ErrorAction SilentlyContinue
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like "*$AppHome\agent\*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

$Shortcuts = @(
    @{ name = 'Sharxearch'; url = 'http://127.0.0.1:38471/'; icon = 'sharxearch.ico'; part = '' }
    @{ name = 'Sharxearch File Optimizer'; url = 'http://127.0.0.1:38472/'; icon = 'optimizer.ico'; part = 'PcTools' }
    @{ name = 'Sharxearch VM Desktop'; url = ''; icon = 'sharxearch.ico'; part = 'Desktop' })
foreach ($s in $Shortcuts) { $s.name += $Suffix }
$ShortcutDirs = @([Environment]::GetFolderPath('Desktop'), (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'))

# ------------------------------------------------------------------ uninstall
if ($Uninstall) {
    Step 'Removing Sharxearch'
    $log = Read-Json $LogPath
    $undo = @()
    if ($log -and $log.elevated) { $undo = @($log.elevated | Where-Object { $_.undo } | ForEach-Object { $_.undo }) }
    if ($WhatIf) {
        Say "[WhatIf] stop the agent, remove the logon task, shortcuts and app files, and delete the search VM '$Distro' with its data"
        if ($undo.Count) { Say ('[WhatIf] revert (one admin prompt): ' + ((@($log.elevated) | ForEach-Object { $_.name }) -join ', ')) }
        return
    }
    if (-not (Confirm-Choice "Delete the search VM '$Distro', including search history and votes?" $true)) { Say 'Nothing was removed.'; return }
    if ($undo.Count) {
        $selfPath = if ($PSCommandPath) { $PSCommandPath } else { Join-Path (Get-Source) 'install.ps1' }
        $r = Invoke-Elevated @{ tasks = @('undo'); undo = $undo; home = $AppHome; setup = (Join-Path (Split-Path $selfPath) 'host\setup') } $selfPath
        if ($r) { $r.done | ForEach-Object { Say "  $($_.name)" }; $r.failed | ForEach-Object { Say "  failed: $_" Yellow } }
    }
    Stop-Agent
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    if ($log -and @($log.parts) -contains 'Tailscale' -and (Test-Path -LiteralPath $TailscaleExe)) {
        $null = Invoke-Native { & $TailscaleExe serve --https=8443 off }
    }
    if (Test-Distro) { $null = Invoke-Native { & wsl.exe --unregister $Distro } }
    foreach ($d in $ShortcutDirs) { foreach ($s in $Shortcuts) { Remove-Item -LiteralPath (Join-Path $d ($s.name + '.lnk')) -ErrorAction SilentlyContinue } }
    foreach ($p in 'agent', 'venv', 'logs') { $x = Join-Path $AppHome $p; if (Test-Path -LiteralPath $x) { Remove-Item -LiteralPath $x -Recurse -Force } }
    if ($DeleteData) {
        $loc = Read-Json (Join-Path $AppHome 'location.json')
        if ($loc -and $loc.index_dir -and (Test-Path -LiteralPath (Join-Path $loc.index_dir '.private'))) { Remove-Item -LiteralPath $loc.index_dir -Recurse -Force }
        Remove-Item -LiteralPath $AppHome -Recurse -Force -ErrorAction SilentlyContinue
        Say 'Settings and file index deleted.'
    } else { Say "Kept your settings, device keys and file index ($AppHome). -DeleteData removes them too." }
    Say 'Left in place: WSL, Python, 7-Zip, Tailscale, and the WSL settings in .wslconfig (your old file, if any: .wslconfig.before-sharxearch).'
    Say 'Files quarantined by the optimizer stay in <drive>:\Sharxearch-Quarantine.'
    Say 'Done.' Green
    return
}

# ------------------------------------------------------------------ phase 0: questions
Say ''
Say 'Sharxearch: a private search engine that runs on this PC, only while you use it.' Cyan
if ([Environment]::OSVersion.Version.Build -lt 22621) { throw 'Sharxearch needs Windows 11 22H2 or newer (for WSL mirrored networking).' }
$src = Get-Source
$self = Join-Path $src 'install.ps1'
$setup = Join-Path $src 'host\setup'
$prev = Read-Json $LogPath
$was = Read-Json (Join-Path $AppHome 'install-choices.json')

Step 'Choices'
if ($Parts) {
    $on = @($Parts | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ -and $_ -ne 'None' })
    $unknown = @($on | Where-Object { $AllParts -notcontains $_ })
    if ($unknown.Count) { throw "Unknown part: $($unknown -join ', '). Choose from: $($AllParts -join ', '), None." }
} else {
    $before = if ($was) { @($was.parts) } else { @('PcTools') }
    $on = @()
    if (Confirm-Choice 'Search the files on this PC too, with the File Optimizer (duplicates, large files, installers...)?' ($before -contains 'PcTools')) { $on += 'PcTools' }
    if (Confirm-Choice 'Use it from your phone and other devices, through Tailscale (your own private network)?' ($before -contains 'Tailscale')) {
        $on += 'Tailscale'
        if (Confirm-Choice '  Let those devices use this PC as a caching, encrypted DNS server?' ($before -contains 'Dns')) { $on += 'Dns' }
        if (Confirm-Choice '  Let a paired phone start TeamViewer on this PC for remote access?' ($before -contains 'TeamViewer')) { $on += 'TeamViewer' }
    }
    if (Confirm-Choice 'Add a KDE desktop to the VM, opened with Remote Desktop (about 1.5 GB)?' ($before -contains 'Desktop')) { $on += 'Desktop' }
    if (Test-Path -LiteralPath "$env:USERPROFILE\.lmstudio\bin\lms.exe") {
        if (Confirm-Choice "Download the suggested AI models with LM Studio ($SmallModel, $LargeModel; about 10 GB)?" ($before -contains 'Models')) { $on += 'Models' }
        if (Confirm-Choice 'Keep LM Studio from logging prompts, and delete its existing server logs?' ($before -contains 'LmLogsOff')) { $on += 'LmLogsOff' }
    }
}
if (($on -contains 'Dns' -or $on -contains 'TeamViewer') -and $on -notcontains 'Tailscale') { throw "The Dns and TeamViewer parts need the Tailscale part." }

$haveDistro = (Get-Command wsl.exe -ErrorAction SilentlyContinue) -and (Test-Distro)
if (-not $haveDistro -and -not $VmDir) {
    $VmDir = Ask 'Folder for the search VM (about 5 GB; more with the desktop)' $(if ($was -and $was.vmDir) { $was.vmDir } else { Get-RoomyFolder 'vm' })
}
if ($on -contains 'PcTools' -and -not $IndexDir) {
    $loc = Read-Json (Join-Path $AppHome 'location.json')
    $IndexDir = Ask 'Folder for the file index (private to your account)' $(if ($loc -and $loc.index_dir) { $loc.index_dir } else { Get-RoomyFolder 'index' })
}
if ($VmDir) { $VmDir = [IO.Path]::GetFullPath($VmDir) }
if ($IndexDir) { $IndexDir = [IO.Path]::GetFullPath($IndexDir) }
if (-not $VpnConfig -and -not $Yes) { $VpnConfig = (Read-Host 'WireGuard config file from your VPN provider, so searches can go through it (Enter to skip; can be added later)').Trim().Trim('"') }
if ($VpnConfig -and -not (Test-Path -LiteralPath $VpnConfig)) { throw "VPN config not found: $VpnConfig" }

if ($on -contains 'PcTools' -and (Get-ScheduledTask -TaskName 'Sharxearch File Optimizer' -ErrorAction SilentlyContinue)) {
    throw 'The standalone Sharxearch File Optimizer is installed and uses the same port. Uninstall it first (its installer with -Uninstall), or run this with -Parts without PcTools.'
}

$py = Find-Python
$tasks = @()
$needWsl = -not (Test-Wsl)
if ($needWsl) { $tasks += 'wsl' }
if (-not $py) { $tasks += 'python' }
$ports = (Invoke-Native { & netsh int ipv4 show excludedportrange protocol=tcp }) -join "`n"
if ($ports -notmatch '(?m)^\s*38470\s+38499') { $tasks += 'ports' }
if ($on -contains 'PcTools') {
    if (-not (@("$env:ProgramFiles\7-Zip\7z.exe", "${env:ProgramFiles(x86)}\7-Zip\7z.exe") | Where-Object { Test-Path -LiteralPath $_ })) { $tasks += '7zip' }
    if ((Get-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock' -Name AllowDevelopmentWithoutDevLicense -ErrorAction SilentlyContinue).AllowDevelopmentWithoutDevLicense -ne 1) { $tasks += 'devmode' }
    if ((Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled -ne 1) { $tasks += 'longpaths' }
}
if ($on -contains 'Tailscale') {
    if (-not (Test-Path -LiteralPath $TailscaleExe)) { $tasks += 'tailscale' }
    $tasks += 'firewall'
}
if ($on -contains 'TeamViewer') { $tasks += 'teamviewer' }
if (($tasks -contains 'python' -or $tasks -contains '7zip' -or $tasks -contains 'tailscale') -and -not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
    throw 'winget (App Installer) is missing. Install it from the Microsoft Store and run this again.'
}

Step 'Plan'
Say ('  Parts:          search engine' + $(if ($on.Count) { ', ' + ($on -join ', ') } else { '' }))
Say ('  Search VM:      ' + $(if ($haveDistro) { "existing WSL distro '$Distro' (updated in place)" } else { "new WSL distro '$Distro' in $VmDir" }))
if ($on -contains 'PcTools') { Say "  File index:     $IndexDir" }
Say "  App folder:     $AppHome"
Say ('  VPN searches:   ' + $(if ($VpnConfig) { "on, using $VpnConfig" } else { 'no new config' }))
Say '  WSL settings:   mirrored networking, stop when idle, hand memory back (.wslconfig; applies to all your distros)'
if ($tasks.Count) { Say ('  Admin changes (one prompt): ' + ($tasks -join ', ')) } else { Say '  Admin changes:  none needed' }
if ($WhatIf) { Say '[WhatIf] nothing was changed.' Yellow; return }
Write-Json @{ parts = $on; vmDir = $VmDir } (Join-Path $AppHome 'install-choices.json')

# ------------------------------------------------------------------ phase 1: one elevated step
$elevated = @()
if ($prev -and $prev.elevated) { $elevated = @($prev.elevated) }
if ($tasks.Count) {
    Step 'Admin-level changes'
    # Python may only just be about to be installed machine-wide; that one goes to Program Files
    $pythonw = if ($py) { Get-BasePythonw $py } else { Join-Path $env:ProgramFiles 'Python312\pythonw.exe' }
    $r = Invoke-Elevated @{ tasks = $tasks; pythonw = $pythonw; dns = ($on -contains 'Dns'); setup = $setup; home = $AppHome
                            sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value } $self
    if ($r) {
        foreach ($d in @($r.done)) {
            Say "  done: $($d.name)" Green
            # keep the first recorded state of a setting: that's the one to go back to
            if ($d.undo -and -not ($elevated | Where-Object { $_.name -eq $d.name })) { $elevated += $d }
        }
        foreach ($f in @($r.failed)) { Say "  failed: $f" Yellow }
    }
    Write-Json @{ version = 1; parts = $on; elevated = $elevated } $LogPath
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
}
if ($needWsl -and -not (Test-Wsl)) {
    Say 'Windows has to restart to finish turning on WSL. Restart, then run the same command again: your answers are saved.' Yellow
    return
}

# ------------------------------------------------------------------ phase 2: agent files (no admin)
Step 'Installing the wake agent'
$py = Find-Python
if (-not $py) { throw 'Python 3.10 or newer was not found. Install it (https://www.python.org/downloads/windows/) and run this again.' }
Stop-Agent
$agentDir = Join-Path $AppHome 'agent'
New-Item -ItemType Directory -Force -Path $agentDir | Out-Null
Copy-Item -Path (Join-Path $src 'host\wake-agent\*') -Destination $agentDir -Force -Exclude 'test_agent.py', '__pycache__'
Copy-Item -LiteralPath (Join-Path $setup 'vm-desktop.ps1') -Destination $agentDir -Force
$venv = Join-Path $AppHome 'venv'
$vpy = Join-Path $venv 'Scripts\python.exe'
$vpyw = Join-Path $venv 'Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $vpy)) { Invoke-Native { & $py -m venv $venv }; if ($LASTEXITCODE) { throw 'Could not create the Python environment.' } }
Say '  installing Python packages (hash-checked)'
Invoke-Native { & $vpy -m pip install --quiet --disable-pip-version-check --require-hashes -r (Join-Path $src 'host\requirements.txt') }
if ($LASTEXITCODE) { throw 'pip install failed.' }

$env:SHARXEARCH_HOME = $AppHome
$agent = Join-Path $agentDir 'wake_agent.py'
$null = Invoke-Native { & $vpy $agent list-devices }               # writes agent.json with the defaults
$cfgPath = Join-Path $AppHome 'agent.json'
$cfg = Read-Json $cfgPath
$set = @{ distro = $Distro; pc_search = ($on -contains 'PcTools'); bind_tailscale = ($on -contains 'Tailscale')
          dns_port = $(if ($on -contains 'Dns') { 53 } else { 0 }); lmstudio_logs_off = ($on -contains 'LmLogsOff') }
foreach ($k in $set.Keys) { $cfg | Add-Member -NotePropertyName $k -NotePropertyValue $set[$k] -Force }
Write-Json $cfg $cfgPath
if ($on -contains 'PcTools') {
    Write-Json @{ index_dir = $IndexDir } (Join-Path $AppHome 'location.json')
    $null = Invoke-Native { & $vpy (Join-Path $agentDir 'file_index.py') init }
    if ($LASTEXITCODE) { throw 'Could not prepare the index folder.' }
    if ($VmDir) {                                                   # the VM's disk is one huge file: nothing to index
        $ixConf = Join-Path $IndexDir 'pcindex.json'
        $c = Read-Json $ixConf
        if ($c -and @($c.exclude) -notcontains $VmDir) { $c.exclude = @(@($c.exclude) + $VmDir | Where-Object { $_ }); Write-Json $c $ixConf }
    }
    Say "  index folder ready: $IndexDir (readable only by you, SYSTEM and Administrators)"
}

# ------------------------------------------------------------------ the search VM
Step 'Setting up the search VM (several minutes the first time)'
if ($haveDistro) { & (Join-Path $setup 'deploy-server.ps1') -Distro $Distro }
else {
    & (Join-Path $setup 'create-vm.ps1') -Distro $Distro -Location $VmDir      # first pass: packages and files
    Invoke-Native { & wsl.exe --terminate $Distro | Out-Null }                 # restart it with systemd on
    & (Join-Path $setup 'deploy-server.ps1') -Distro $Distro                   # second pass: start the services
}
if ($VpnConfig) { & (Join-Path $setup 'install-vpn-config.ps1') -Path $VpnConfig -Distro $Distro }
if ($on -contains 'Desktop') {
    Step 'VM desktop'
    & wsl.exe -d $Distro -u root -- sh /opt/sharxearch/src/desktop/setup-desktop.sh
    if ($LASTEXITCODE) { Say '  the desktop could not be installed; run the installer again to retry' Yellow }
}
$lms = "$env:USERPROFILE\.lmstudio\bin\lms.exe"
if ($on -contains 'Models' -and (Test-Path -LiteralPath $lms)) {
    Step 'AI models'
    foreach ($m in $SmallModel, $LargeModel) { & $lms get $m --yes; if ($LASTEXITCODE) { Say "  could not download $m; get it inside LM Studio" Yellow } }
}

# ------------------------------------------------------------------ start
if (-not $NoStart) {
    Step 'Logon task and shortcuts'
    $action = New-ScheduledTaskAction -Execute $vpyw -Argument ('"{0}" run' -f $agent) -WorkingDirectory $agentDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force `
        -Description 'Starts the Sharxearch search VM when someone searches, and stops it when idle (runs as you).' | Out-Null
    Start-ScheduledTask -TaskName $TaskName
    $browser = Get-Browser
    $wsh = New-Object -ComObject WScript.Shell
    foreach ($d in $ShortcutDirs) {
        foreach ($s in $Shortcuts) {
            if ($s.part -and $on -notcontains $s.part) { continue }
            $lnk = $wsh.CreateShortcut((Join-Path $d ($s.name + '.lnk')))
            if (-not $s.url) {
                $lnk.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
                $lnk.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Distro {1}' -f (Join-Path $agentDir 'vm-desktop.ps1'), $Distro
            } elseif ($browser -and $s.part) { $lnk.TargetPath = $browser; $lnk.Arguments = '--app=' + $s.url }
            else { $lnk.TargetPath = "$env:SystemRoot\explorer.exe"; $lnk.Arguments = $s.url }       # the default browser
            $lnk.IconLocation = (Join-Path $agentDir $s.icon) + ',0'
            $lnk.Description = $s.name
            $lnk.Save()
        }
    }
    Say '  the agent runs at logon (hidden, as you); started now'
    if ($on -contains 'Tailscale') {
        Step 'Tailscale'
        try { & (Join-Path $setup 'setup-tailscale.ps1') } catch { Say "  $($_.Exception.Message) Run host\setup\setup-tailscale.ps1 again when that's done." Yellow }
    }
}
Write-Json @{ version = 1; installed = (Get-Date).ToString('s'); app = $AppHome; distro = $Distro; parts = $on; elevated = $elevated } $LogPath

Step 'Done'
Say '  Search:          http://127.0.0.1:38471/  (the first search after a pause takes about 10-20 s while the VM starts)' Green
if ($on -contains 'PcTools') { Say '  File Optimizer:  http://127.0.0.1:38472/  (the first scan starts 3 minutes after the agent does)' Green }
if (-not (Test-Path -LiteralPath $lms)) {
    Say '  AI features (short answers from sources, broader searches, chat) need LM Studio: https://lmstudio.ai'
    Say "  Install it, then download $SmallModel and $LargeModel in it. Everything else works without it."
}
Say '  Remove later with: install.ps1 -Uninstall'
