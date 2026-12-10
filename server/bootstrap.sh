#!/usr/bin/env bash
# Sharxearch VM bootstrap. Run as root inside the distro from the unpacked source dir:
#   bash /opt/sharxearch/src/bootstrap.sh
# Idempotent: safe to re-run after every deploy.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
OPT=/opt/sharxearch
DATA=/var/lib/sharxearch
ETC=/etc/sharxearch
export DEBIAN_FRONTEND=noninteractive

log() { printf '\n==> %s\n' "$*"; }

log "packages"
if [ ! -f /var/lib/sharxearch/.apt-done ] || ! command -v docker >/dev/null || ! command -v microsocks >/dev/null || [ "${SHARXEARCH_APT:-0}" = 1 ]; then
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends \
    ca-certificates curl python3 python3-venv sqlite3 \
    docker.io docker-cli docker-compose systemd-resolved unattended-upgrades \
    wireguard-tools microsocks socat >/dev/null
  # never let a packaged proxy listen on its own (mirrored networking would expose it on the LAN)
  systemctl disable --now microsocks.service 2>/dev/null || true
  systemctl mask microsocks.service 2>/dev/null || true
  mkdir -p "$DATA" && touch "$DATA/.apt-done"
fi

# Before systemd is PID 1, systemd-resolved can't answer; use plain Quad9 until the restart.
if [ ! -d /run/systemd/system ] || ! getent hosts deb.debian.org >/dev/null 2>&1; then
  rm -f /etc/resolv.conf; printf 'nameserver 9.9.9.9\nnameserver 149.112.112.112\n' > /etc/resolv.conf
fi

log "service user and directories"
id sharxearch >/dev/null 2>&1 || useradd --system --create-home --home-dir /home/sharxearch --shell /usr/sbin/nologin sharxearch
install -d -m 0755 "$OPT" "$ETC"
install -d -m 0700 -o sharxearch -g sharxearch "$DATA"

log "orchestrator"
rm -rf "$OPT/orchestrator.new"
cp -r "$SRC/orchestrator" "$OPT/orchestrator.new"
rm -rf "$OPT/orchestrator" && mv "$OPT/orchestrator.new" "$OPT/orchestrator"
[ -x "$OPT/venv/bin/python" ] || python3 -m venv "$OPT/venv"
"$OPT/venv/bin/pip" install -q --upgrade pip
"$OPT/venv/bin/pip" install -q -r "$OPT/orchestrator/requirements.txt"
touch "$ETC/orchestrator.env"

log "searxng"
install -d -m 0755 "$OPT/searxng"
cp "$SRC/searxng/docker-compose.yml" "$OPT/searxng/"
# Regenerate settings on every deploy (so template changes apply), keeping each instance's secret.
gen_settings() {  # $1 = output file, $2 = extra yaml appended under "outgoing:"
  old=$(sed -n 's/^[[:space:]]*secret_key:[[:space:]]*"\(.*\)"/\1/p' "$1" 2>/dev/null || true)
  secret=${old:-$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')}
  { sed "s/__SECRET__/$secret/" "$SRC/searxng/settings.template.yml"; printf '%b' "$2"; } > "$1.new"
  mv "$1.new" "$1"
}
gen_settings "$OPT/searxng/settings.yml" ""
# VPN instance: everything through the VPN SOCKS proxy, with more patience for the extra hop
gen_settings "$OPT/searxng/settings-vpn.yml" '  proxies:\n    all://:\n      - socks5h://10.200.0.2:1080\n'
sed -i 's/^  request_timeout: .*/  request_timeout: 7.0/; s/^  max_request_timeout: .*/  max_request_timeout: 12.0/' "$OPT/searxng/settings-vpn.yml"
chmod 0644 "$OPT/searxng/settings.yml" "$OPT/searxng/settings-vpn.yml"

log "vpn egress"
install -d -m 0755 "$OPT/vpn"
install -m 0755 "$SRC/vpn/"*.sh "$OPT/vpn/"
VPN_UNITS="sharxearch-vpn sharxearch-vpn-socks sharxearch-vpn-forward"
if [ -f "$ETC/vpn.conf" ]; then
  chmod 0600 "$ETC/vpn.conf"
  echo "SHARXEARCH_COMPOSE_PROFILE=vpn" > "$ETC/searxng.env"
  HAVE_VPN=1
else
  echo "SHARXEARCH_COMPOSE_PROFILE=direct" > "$ETC/searxng.env"
  HAVE_VPN=0
  echo "(no $ETC/vpn.conf yet: VPN searches stay disabled)"
fi

log "encrypted DNS (Quad9 over TLS)"
# Docker networks from a fixed pool. With mirrored networking the VM sees the host's routes, and a
# full-tunnel VPN on Windows (0/1 + 128/1) overlaps every default Docker pool, so compose fails.
install -d /etc/docker
if ! cmp -s "$SRC/docker-daemon.json" /etc/docker/daemon.json; then
  cp "$SRC/docker-daemon.json" /etc/docker/daemon.json
  [ -d /run/systemd/system ] && systemctl restart docker
fi
install -d /etc/systemd/resolved.conf.d
cp "$SRC/resolved-quad9.conf" /etc/systemd/resolved.conf.d/quad9.conf
if [ -d /run/systemd/system ]; then
  systemctl restart systemd-resolved
  ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf
fi

log "wsl.conf, keepalive, systemd units"
cp "$SRC/wsl.conf" /etc/wsl.conf
# remove the empty Windows-drive mount points left from the first boot (automount is off)
for d in /mnt/?; do mountpoint -q "$d" || rmdir "$d" 2>/dev/null || true; done
install -m 0755 "$SRC/keepalive.sh" /usr/local/sbin/sharxearch-keepalive
cp "$SRC/systemd/"*.service "$SRC/systemd/"*.timer /etc/systemd/system/

if [ -d /run/systemd/system ]; then
  systemctl daemon-reload
  systemctl enable -q systemd-resolved docker sharxearch-searxng sharxearch-orchestrator
  systemctl restart systemd-resolved
  systemctl start docker
  if [ "$HAVE_VPN" = 1 ]; then
    systemctl enable -q $VPN_UNITS
    systemctl restart $VPN_UNITS
    systemctl enable -q --now sharxearch-vpn-watchdog.timer
  else
    systemctl disable -q --now $VPN_UNITS sharxearch-vpn-watchdog.timer 2>/dev/null || true
  fi
  systemctl restart sharxearch-searxng
  systemctl restart sharxearch-orchestrator
  log "status"
  systemctl --no-pager --lines=0 status sharxearch-orchestrator sharxearch-searxng $( [ "$HAVE_VPN" = 1 ] && echo $VPN_UNITS ) | grep -E 'Active|●' || true
else
  # first run: systemd isn't PID 1 until the distro restarts with the new wsl.conf
  systemctl enable systemd-resolved docker sharxearch-searxng sharxearch-orchestrator 2>/dev/null || \
    for u in systemd-resolved docker sharxearch-searxng sharxearch-orchestrator; do
      f=$(ls /etc/systemd/system/$u.service /lib/systemd/system/$u.service /usr/lib/systemd/system/$u.service 2>/dev/null | head -1)
      [ -n "$f" ] && ln -sf "$f" /etc/systemd/system/multi-user.target.wants/$u.service
    done
  echo "systemd not running yet: restart the distro (wsl --terminate sharxearch) to start services."
fi
if command -v xrdp >/dev/null 2>&1; then
  log "desktop (xrdp) settings"
  sh "$SRC/desktop/setup-desktop.sh" --config-only
fi
log "done"
