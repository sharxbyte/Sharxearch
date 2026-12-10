#!/bin/sh
# Bring up VPN egress (any WireGuard provider) in an isolated network namespace ("searchvpn").
# The namespace's ONLY route out is wg0: if the tunnel is down, VPN traffic goes nowhere (fail closed).
set -eu
CONF=/etc/sharxearch/vpn.conf
NS=searchvpn
[ -r "$CONF" ] || { echo "missing $CONF" >&2; exit 1; }

"$(dirname "$0")/sharxearch-vpn-down.sh" 2>/dev/null || true

addr=$(sed -n 's/^[[:space:]]*Address[[:space:]]*=[[:space:]]*//p' "$CONF" | tr ',' '\n' | grep -v ':' | head -1 | tr -d ' ')
dns=$(sed -n 's/^[[:space:]]*DNS[[:space:]]*=[[:space:]]*//p' "$CONF" | tr ',' '\n' | grep -v ':' | head -1 | tr -d ' ')
[ -n "$addr" ] || { echo "no IPv4 Address in $CONF" >&2; exit 1; }

ip netns add $NS
ip -n $NS link set lo up

# WireGuard: created in the root namespace (its UDP socket stays here to reach the endpoint),
# then moved into the namespace, where it becomes the default route.
ip link add sxwg0 type wireguard
wg setconf sxwg0 /dev/stdin <<EOF
$(wg-quick strip "$CONF")
EOF
ip link set sxwg0 netns $NS
ip -n $NS addr add "$addr" dev sxwg0
ip -n $NS link set sxwg0 mtu 1420 up
ip -n $NS route add default dev sxwg0

# veth so local consumers (SearXNG-vpn container, socat forwarder) can reach the SOCKS proxy
ip link add sxv0 type veth peer name sxv1
ip link set sxv1 netns $NS
ip addr add 10.200.0.1/30 dev sxv0
ip link set sxv0 up
ip -n $NS addr add 10.200.0.2/30 dev sxv1
ip -n $NS link set sxv1 up

# DNS inside the namespace goes to the provider's resolver through the tunnel
mkdir -p /etc/netns/$NS
echo "nameserver ${dns:-9.9.9.9}" > /etc/netns/$NS/resolv.conf

mkdir -p /run/sharxearch && touch /run/sharxearch/vpn-up
echo "VPN namespace up ($addr)"