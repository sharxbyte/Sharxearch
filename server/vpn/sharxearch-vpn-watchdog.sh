#!/bin/bash
# Restarts the VPN egress if the tunnel has silently stopped passing traffic (the WireGuard
# handshake can look healthy while nothing gets through). Searches fail closed meanwhile, so
# this only restores service; it never opens a non-VPN route.
set -u
probe() { ip netns exec searchvpn ping -c 2 -W 3 -q 9.9.9.9 >/dev/null 2>&1; }
[ -e /run/sharxearch/vpn-up ] || exit 0          # VPN not started (or deliberately stopped)
probe && exit 0
sleep 5
probe && exit 0
echo "VPN tunnel not passing traffic; restarting egress"
systemctl restart sharxearch-vpn sharxearch-vpn-socks sharxearch-vpn-forward
