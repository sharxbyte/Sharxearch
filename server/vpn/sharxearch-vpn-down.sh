#!/bin/sh
rm -f /run/sharxearch/vpn-up
ip link del sxv0 2>/dev/null || true
ip link del sxwg0 2>/dev/null || true
ip netns del searchvpn 2>/dev/null || true