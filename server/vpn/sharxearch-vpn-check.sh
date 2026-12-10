#!/bin/sh
# Show exit IP seen by the internet: root namespace vs. VPN namespace (should differ).
echo "direct: $(curl -s -m 8 https://ipv4.icanhazip.com)"
echo "vpn:    $(curl -s -m 8 --socks5-hostname 10.200.0.2:1080 https://ipv4.icanhazip.com)"
ip netns exec searchvpn wg show sxwg0 latest-handshakes 2>/dev/null | awk '{print "handshake: " (systime()-$2) "s ago"}'