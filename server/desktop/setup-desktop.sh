#!/bin/sh
# Optional KDE Plasma desktop for the Sharxearch VM, reached from Windows over RDP on 127.0.0.1:3390
# (the "Sharxearch VM Desktop" shortcut). xrdp listens on loopback only and isn't started at boot:
# the shortcut starts it. Run once as root to install; bootstrap.sh re-applies the settings
# (--config-only) whenever xrdp is installed.
set -eu
PORT=3390

if [ "${1:-}" != "--config-only" ]; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  # No recommends: keeps out sddm (a display manager has no screen here) and NetworkManager (WSL owns networking).
  apt-get install -y -q --no-install-recommends \
    kde-plasma-desktop plasma-workspace konsole dolphin kate systemsettings \
    xrdp xorgxrdp xserver-xorg-core xauth dbus-x11 breeze breeze-icon-theme fonts-noto-core \
    firefox-esr pipewire-pulse
fi

# xrdp: loopback only, port 3390 (3389 belongs to Windows), not at boot.
sed -i "0,/^port=/s|^port=.*|port=tcp://127.0.0.1:$PORT|" /etc/xrdp/xrdp.ini
systemctl disable -q xrdp xrdp-sesman 2>/dev/null || true

# WSLg mounts a read-only /tmp/.X11-unix over the real one, so xrdp's X server can't create its socket.
# Nothing in this VM uses WSLg, so take that mount away before xrdp starts.
install -d /etc/systemd/system/xrdp-sesman.service.d
cat > /etc/systemd/system/xrdp-sesman.service.d/sharxearch.conf <<'UNIT'
[Service]
ExecStartPre=-/bin/sh -c 'for i in 1 2 3 4; do mountpoint -q /tmp/.X11-unix || break; umount -l /tmp/.X11-unix; done; install -d -m 1777 /tmp/.X11-unix'
UNIT
install -d /etc/systemd/system/xrdp.service.d
cat > /etc/systemd/system/xrdp.service.d/sharxearch.conf <<'UNIT'
[Unit]
Requires=xrdp-sesman.service
After=xrdp-sesman.service
UNIT
systemctl daemon-reload

# Plasma (X11) for every RDP login.
cat > /etc/xrdp/startwm.sh <<'WM'
#!/bin/sh
# Sharxearch: KDE Plasma for RDP sessions
unset DBUS_SESSION_BUS_ADDRESS XDG_RUNTIME_DIR WAYLAND_DISPLAY
export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=KDE XDG_SESSION_DESKTOP=KDE DESKTOP_SESSION=plasma
[ -r /etc/profile ] && . /etc/profile
exec dbus-run-session -- startplasma-x11
WM
chmod 755 /etc/xrdp/startwm.sh

# No "authentication required to create a color profile" prompts in remote sessions.
install -d /etc/polkit-1/rules.d
cat > /etc/polkit-1/rules.d/50-sharxearch-colord.rules <<'RULE'
polkit.addRule(function(action, subject) {
  if (action.id.indexOf("org.freedesktop.color-manager.") === 0) { return polkit.Result.YES; }
});
RULE
echo "desktop configured (RDP on 127.0.0.1:$PORT)"
