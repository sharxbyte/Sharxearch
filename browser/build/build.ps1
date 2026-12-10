<#
.SYNOPSIS
  Builds the Sharxearch browser: upstream ungoogled-chromium-windows + our GN overrides + our
  patch series (browser\patches\series), then packages it.

  Our patches are applied as a third series after upstream's two, by registering them in the
  upstream Windows series file (idempotent; reset with -Clean).
#>
param(
    [string]$Root = (Join-Path $PSScriptRoot "..\build-root"),
    [int]$Jobs = [Math]::Max(1, [Environment]::ProcessorCount - 4),            # leave a few of your CPU threads for the desktop
    [switch]$Clean,             # wipe build\ (keeps build\download_cache)
    [switch]$NoPackage,
    [switch]$Resume,            # continue an interrupted build in place (no re-download/re-patch)
    [string]$Log = (Join-Path $Root "build.log")   # build.py/ninja output goes here (stderr included)
)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $Root "ungoogled-chromium-windows")).Path
$ours = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

# --- reset upstream tree to the pinned state, then layer our changes on top
# the clone may be owned by Administrators (created from an elevated prompt): trust just this repo
$safe = @("-c", "safe.directory=$($repo -replace '\\','/')", "-c", "safe.directory=$($repo -replace '\\','/')/ungoogled-chromium")
git @safe -C $repo checkout --quiet -- patches/series flags.windows.gn
if ($LASTEXITCODE -ne 0) { throw "git checkout in upstream repo failed" }
# same exception for any git that build.py runs (process-scoped, global gitconfig untouched)
$env:GIT_CONFIG_COUNT = "2"
$env:GIT_CONFIG_KEY_0 = "safe.directory"; $env:GIT_CONFIG_VALUE_0 = $safe[1].Split("=", 2)[1]
$env:GIT_CONFIG_KEY_1 = "safe.directory"; $env:GIT_CONFIG_VALUE_1 = $safe[3].Split("=", 2)[1]
if ($Resume -and $Clean) { throw "-Resume and -Clean are mutually exclusive" }
if ($Clean -and (Test-Path "$repo\build")) {
    Get-ChildItem "$repo\build" -Force | Where-Object Name -ne "download_cache" | Remove-Item -Recurse -Force
}

# GN args: override keys in flags.windows.gn (duplicate assignments are a GN error)
$flags = [ordered]@{}
foreach ($l in Get-Content "$repo\flags.windows.gn") { if ($l -match '^\s*([\w]+)\s*=\s*(.+)$') { $flags[$Matches[1]] = $Matches[2] } }
foreach ($l in Get-Content "$ours\build\flags.sharxearch.gn") { if ($l -match '^\s*([\w]+)\s*=\s*(.+)$') { $flags[$Matches[1]] = $Matches[2] } }
Set-Content "$repo\flags.windows.gn" ($flags.Keys | ForEach-Object { "$_=$($flags[$_])" }) -Encoding ascii

# Patches: copy ours under patches\sharxearch\ and append to the Windows series
$dest = Join-Path $repo "patches\sharxearch"
if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
New-Item -ItemType Directory -Force $dest | Out-Null
$series = Get-Content "$ours\patches\series" | Where-Object { $_ -and -not $_.StartsWith("#") }
foreach ($p in $series) {
    $target = Join-Path $dest $p
    New-Item -ItemType Directory -Force (Split-Path $target) | Out-Null
    Copy-Item (Join-Path "$ours\patches" $p) $target
    Add-Content "$repo\patches\series" "sharxearch/$($p -replace '\\','/')" -Encoding ascii
}
Write-Host "Applied $($series.Count) Sharxearch patch(es) and GN overrides."

# --- build inside the VS developer environment
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$vcvars = Join-Path (& $vswhere -latest -property installationPath) "VC\Auxiliary\Build\vcvars64.bat"
$env:PATH = "$(Split-Path $vswhere);$env:PATH"   # VS 2026's vcvars calls vswhere.exe by bare name
# Chromium pins an exact Windows SDK (SDK_VERSION in build/toolchain/win/setup_toolchain.py) and
# calls vcvarsall with it itself, so that exact SDK - headers *and* Debugging Tools - must be installed.
$kits = "${env:ProgramFiles(x86)}\Windows Kits\10"
$tc = Join-Path $repo "build\src\build\toolchain\win\setup_toolchain.py"
$sdk = $null
if (Test-Path $tc) { $sdk = (Select-String $tc -Pattern "^SDK_VERSION\s*=\s*'([\d.]+)'").Matches[0].Groups[1].Value }
if (-not $sdk) { $sdk = "10.0.28000.0" }   # what Chromium 158 requires; checked again once the source is unpacked
if (-not (Test-Path "$kits\Include\$sdk\um\windows.h") -or -not (Test-Path "$kits\Debuggers\x64\dbghelp.dll")) {
    $short = ($sdk -split '\.')[0..2] -join '.'
    throw "Windows SDK $sdk (with Debugging Tools) is required. From an admin prompt run:`n  winget install --id Microsoft.WindowsSDK.$short -e --override `"/features + /quiet /norestart`""
}Write-Host "Using Windows SDK $sdk"
# build.py logs to stderr; PowerShell 5.1 would turn that into terminating errors, so let cmd
# handle the redirection and judge success only by exit codes.
$ErrorActionPreference = "Continue"
"=== build $(if ($Resume) {'resumed'} else {'started'}) $(Get-Date -Format s) (jobs=$Jobs, sdk=$sdk) ===" | Out-File $Log -Encoding utf8 -Append:$Resume
Push-Location $repo
try {
    if ($Resume) {
        # build.py --ci skips finished stages; it also caps each ninja run at 3.5 h (exit 124), so loop.
        # A failed "gn gen" leaves gn.exe behind without build files: remove it so gn gen reruns.
        $src = Join-Path $repo "build\src"
        if (-not (Test-Path "$src\out\Default\build.ninja")) { Remove-Item "$src\out\Default\gn.exe" -ErrorAction SilentlyContinue }
        do {
            cmd /c "`"$vcvars`" $sdk >nul && python -u build.py --tarball --ci -j $Jobs >> `"$Log`" 2>&1"
        } while ($LASTEXITCODE -eq 124)
        if ($LASTEXITCODE -ne 0) { throw "build.py failed ($LASTEXITCODE)" }
        $NoPackage = $true      # --ci already ran package.py
    } else {
        cmd /c "`"$vcvars`" $sdk >nul && python -u build.py --tarball -j $Jobs >> `"$Log`" 2>&1"
        if ($LASTEXITCODE -ne 0) { throw "build.py failed ($LASTEXITCODE)" }
    }
    if (-not $NoPackage) {
        cmd /c "`"$vcvars`" $sdk >nul && python -u package.py >> `"$Log`" 2>&1"
        if ($LASTEXITCODE -ne 0) { throw "package.py failed" }
        Get-ChildItem "$repo\build" -Filter "ungoogled-chromium_*" | Select-Object Name, Length
    }
} finally { Pop-Location }





