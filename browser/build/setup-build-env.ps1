<#
.SYNOPSIS
  One-time setup for building the Sharxearch browser (ungoogled-chromium-windows fork).
  Installs the missing pieces (one UAC prompt each) and clones the pinned upstream into
  browser\build-root (make that a junction to another drive if this one is short of space: about 150 GB).
#>
param(
    [string]$Tag = "158.0.8127.88-1.1",
    [string]$Root = (Join-Path $PSScriptRoot "..\build-root")
)
$ErrorActionPreference = "Stop"
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$vsPath = & $vswhere -latest -property installationPath

# 1. Visual Studio components Chromium needs (C++ desktop + ATL/MFC)
$need = @('Microsoft.VisualStudio.Component.VC.ATLMFC', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
          'Microsoft.VisualStudio.Component.Windows11SDK.26100')
$missing = $need | Where-Object { -not (& $vswhere -latest -requires $_ -property installationPath) }
if ($missing) {
    Write-Host "Adding VS components: $($missing -join ', ')"
    $args = @("modify", "--installPath", "`"$vsPath`"", "--passive", "--norestart") + ($missing | ForEach-Object { "--add", $_ })
    Start-Process "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\setup.exe" -ArgumentList $args -Verb RunAs -Wait
}

# 2. The exact Windows SDK Chromium 158 pins (build/toolchain/win/setup_toolchain.py SDK_VERSION),
#    with all features incl. Debugging Tools (dbghelp.dll for the toolchain/packaging step)
$sdkVer = "10.0.28000"
if (-not (Test-Path "${env:ProgramFiles(x86)}\Windows Kits\10\Include\$sdkVer.0\um\windows.h")) {
    Write-Host "Installing Windows SDK $sdkVer ..."
    winget install --id "Microsoft.WindowsSDK.$sdkVer" -e --accept-source-agreements --accept-package-agreements `
        --override "/features + /quiet /norestart"
}

# 3. Python bits build.py needs
python -m pip install --quiet "httplib2==0.22.0" "clang==21.1.7"
$pyDir = Split-Path (Get-Command python.exe).Source
if (-not (Test-Path (Join-Path $pyDir "python3.exe"))) {
    Copy-Item (Join-Path $pyDir "python.exe") (Join-Path $pyDir "python3.exe")
}

# 4. Upstream source scripts at the pinned tag
New-Item -ItemType Directory -Force $Root | Out-Null
$repo = Join-Path $Root "ungoogled-chromium-windows"
if (-not (Test-Path (Join-Path $repo ".git"))) {
    git clone --recurse-submodules https://github.com/ungoogled-software/ungoogled-chromium-windows.git $repo
}
git -C $repo fetch --tags --quiet
git -C $repo checkout --quiet --recurse-submodules $Tag
git -C $repo submodule update --init --recursive --quiet
Write-Host "Upstream ready at $repo ($Tag)."

