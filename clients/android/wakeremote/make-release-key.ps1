<#
.SYNOPSIS
  One-time: creates the WakeRemote release signing key in %LOCALAPPDATA%\Sharxearch\android
  (outside the repo) with a random password, and the signing.properties Gradle reads.
  BACK UP that folder: Android only installs updates signed with the same key.
#>
param([string]$Jdk = "C:\Program Files\Android\Android Studio\jbr")
$ErrorActionPreference = "Stop"
$dir = Join-Path $env:LOCALAPPDATA "Sharxearch\android"
$store = Join-Path $dir "wakeremote-release.jks"
if (Test-Path $store) { Write-Host "Key already exists: $store"; return }
New-Item -ItemType Directory -Force $dir | Out-Null
$bytes = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$pw = [Convert]::ToBase64String($bytes) -replace '[+/=]', 'x'
& "$Jdk\bin\keytool.exe" -genkeypair -keystore $store -storetype PKCS12 -alias wakeremote -keyalg RSA -keysize 4096 `
    -validity 10000 -storepass $pw -keypass $pw -dname "CN=WakeRemote" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "keytool failed" }
$props = "storeFile=$($store -replace '\\', '/')`nstorePassword=$pw`nkeyAlias=wakeremote`nkeyPassword=$pw`n"
[IO.File]::WriteAllText((Join-Path $dir "signing.properties"), $props)
Write-Host "Release key created in $dir - back this folder up somewhere safe."
