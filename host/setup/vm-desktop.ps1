<#
.SYNOPSIS
  Opens the Sharxearch VM's KDE Plasma desktop (the "Sharxearch VM Desktop" shortcut).
  Starts the VM if needed, starts its RDP server (loopback only, 127.0.0.1:3390), and connects with
  Remote Desktop. The VM stays up while the desktop window is open. Sign in as "sharxearch"; the first
  time, this asks you to set that account's password (the VM's own account, not your Windows one).
#>
param([string]$Distro = 'sharxearch', [int]$Port = 3390)
$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'Sharxearch VM Desktop'

function Invoke-Wsl {
    # wsl.exe writes some messages to stderr; judge by exit code (PowerShell 5.1 + Stop would throw)
    $ErrorActionPreference = 'Continue'
    $out = & wsl.exe -d $Distro -u root -- @args 2>&1
    return @{ Code = $LASTEXITCODE; Out = ($out | Out-String) }
}

Write-Host 'Starting the Sharxearch VM...'
$keep = Start-Process -FilePath 'wsl.exe' -ArgumentList @('-d', $Distro, '-u', 'root', '--exec', '/usr/local/sbin/sharxearch-keepalive') -WindowStyle Hidden -PassThru
try {
    $st = Invoke-Wsl passwd -S sharxearch
    if ($st.Code -ne 0) { throw "The VM didn't start: $($st.Out)" }
    if (($st.Out -split '\s+')[1] -ne 'P') {
        Write-Host ''
        Write-Host 'First time: choose a password for the VM desktop account "sharxearch".'
        Write-Host '(This is the VM''s own account, not your Windows password. Typing is hidden.)'
        $ErrorActionPreference = 'Continue'
        & wsl.exe -d $Distro -u root -- passwd sharxearch
        $ErrorActionPreference = 'Stop'
        if ($LASTEXITCODE -ne 0) { throw 'Password not set.' }
    }
    $r = Invoke-Wsl systemctl start xrdp
    if ($r.Code -ne 0) { throw "Couldn't start the VM's desktop server: $($r.Out)" }

    $deadline = (Get-Date).AddSeconds(30)
    $up = $false
    while (-not $up -and (Get-Date) -lt $deadline) {
        $c = New-Object System.Net.Sockets.TcpClient
        try { $c.Connect('127.0.0.1', $Port); $up = $true } catch { Start-Sleep -Milliseconds 500 } finally { $c.Close() }
    }
    if (-not $up) { throw "The VM's desktop server didn't answer on 127.0.0.1:$Port." }

    $rdp = Join-Path $env:LOCALAPPDATA 'Sharxearch\vm-desktop.rdp'
    @(
        "full address:s:127.0.0.1:$Port", 'username:s:sharxearch', 'prompt for credentials:i:1',
        'authentication level:i:0', 'screen mode id:i:2', 'dynamic resolution:i:1', 'smart sizing:i:1',
        'session bpp:i:32', 'redirectclipboard:i:1', 'audiomode:i:0', 'drivestoredirect:s:'
    ) | Set-Content -LiteralPath $rdp -Encoding ASCII

    Write-Host 'Connecting... sign in as sharxearch. Keep this window open while you use the desktop.'
    Add-Type -Namespace Sharxearch -Name Win -MemberDefinition '[DllImport("user32.dll")] public static extern bool ShowWindow(System.IntPtr h, int n); [DllImport("kernel32.dll")] public static extern System.IntPtr GetConsoleWindow();'
    [void][Sharxearch.Win]::ShowWindow([Sharxearch.Win]::GetConsoleWindow(), 6)      # minimize this window
    Start-Process -FilePath "$env:SystemRoot\System32\mstsc.exe" -ArgumentList ('"' + $rdp + '"') -Wait
}
catch {
    Write-Host ''
    Write-Host $_.Exception.Message -ForegroundColor Red
    Read-Host 'Press Enter to close'
}
finally {
    if ($keep -and -not $keep.HasExited) { Stop-Process -Id $keep.Id -Force -ErrorAction SilentlyContinue }
}
