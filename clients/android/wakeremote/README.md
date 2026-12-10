# WakeRemote (Android)

One button that makes sure TeamViewer is running on the PC, plus three status lights: PC online, internet, and TeamViewer. It talks to the Sharxearch wake agent over Tailscale (port 38470) using a phone-only key with the `remote` scope. That key can't wake the search VM or do anything else.

## Install
1. Build the APK (needs Android Studio). It ends up at `app/build/outputs/apk/release/app-release.apk`:
   ```powershell
   $env:JAVA_HOME = "C:\Program Files\Android\Android Studio\jbr"
   .\make-release-key.ps1          # one time; key goes to %LOCALAPPDATA%\Sharxearch\android (back it up)
   .\gradlew.bat assembleRelease
   ```
   Android only installs updates signed with the same key. If you lose the key, you have to uninstall and re-pair. The debug APK (`assembleDebug`) uses a different key, so don't mix the two on one phone.
2. Copy the APK to the phone and open it to install. Android will ask you to allow installs from that source.
3. The phone needs the **Tailscale** app connected to the same tailnet. For the **Open TeamViewer** button, also install the TeamViewer app.

## Pair the phone
On the PC (one time):
```powershell
cd "$env:LOCALAPPDATA\Sharxearch\agent"
..\venv\Scripts\python.exe wake_agent.py add-device my-phone --scope remote --host your-pc.your-tailnet.ts.net --qr
```
In the app, tap **Pair**, then **Scan pairing QR code**. Alternatively, choose **Paste pairing code** and paste the JSON line.

The QR code and JSON contain the phone's key. Don't send them through chat or email. Scan the code straight off the screen, then clear the terminal.

The key is stored encrypted with a non-exportable Android Keystore key and excluded from backups.

**Lost phone?** Run `..\venv\Scripts\python.exe wake_agent.py revoke-device my-phone`.

## Status lights
| Light | Green | Red | Grey |
|---|---|---|---|
| PC | The agent answered | Unreachable (Tailscale off, or the PC is off or asleep) | — |
| Internet | The PC can reach the internet (Quad9 on TCP 443) | No internet | Unknown |
| TeamViewer | The app is open and its service is running | Not installed | Closed: tap the button |

The app checks status every 5 s only while it's on screen, and never in the background.

## Home-screen widget
Long-press the home screen, choose **Widgets**, then **WakeRemote**.
- Tap the lights to refresh.
- Tap **Wake for remote access** to start TeamViewer.
- Tap the title to open the app.

The widget never updates on its own, so it uses no battery.

## Closing TeamViewer afterwards
When TeamViewer is open, the app shows **Close TeamViewer on the PC** (it asks you to confirm first). This closes the TeamViewer window and tray app and ends any session in progress. The TeamViewer service keeps running, so the next wake is fast.

## If the TeamViewer service itself is stopped
The agent runs without admin rights, so it can only start the service after a one-time grant. From an admin PowerShell on the PC, run:
```powershell
& .\host\setup\grant-teamviewer-service.ps1     # from the Sharxearch folder (the installer can do this for you)
```
This allows only start, stop and query on that one service, and backs up the original permissions. Add `-Undo` to restore them.
