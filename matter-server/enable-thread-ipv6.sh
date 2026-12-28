#!/bin/bash
# Let Home Assistant's Matter server reach Thread devices through the HomePod minis
# (9 Nov 2026). IPv6 has been off on every interface since April (sysctl.conf and
# sysctl.d/99-disable-ipv6.conf); this turns it on for the LAN port enp1s0 only. There
# is no IPv6 internet here, so the server gets local addresses only (fe80:: and the
# HomePods' fd.. prefix) plus the HomePods' routes to the Thread network.
# Undo: sudo bash enable-thread-ipv6.sh --undo
set -euo pipefail
IF=enp1s0
CONF=/etc/sysctl.d/99-thread.conf
MODULE=/etc/modules-load.d/matter-conntrack.conf
LOG=/home/user/server/matter-server/enable-thread-ipv6.log
[ "$(id -u)" = 0 ] || { echo 'Run it with sudo.'; exit 1; }
exec > >(tee "$LOG") 2>&1
chown user:user "$LOG"
date

if [ "${1:-}" = --undo ]; then
  rm -f "$CONF" "$MODULE"
  sysctl -w net.ipv6.conf.$IF.disable_ipv6=1 net.netfilter.nf_conntrack_udp_timeout_stream=120
  ufw --force delete allow in on $IF from fd00::/8 || true
  ufw --force delete allow in on $IF from fe80::/10 || true
  echo "IPv6 is off again on $IF."
  exit
fi

echo '--- firewall before'
ufw status verbose
cat > "$CONF" <<EOF
# Thread devices through the HomePod minis' border routers (Matter server, 9 Nov 2026).
# Sorts after 99-disable-ipv6.conf and 99-tailscale.conf, so these win for $IF.
net.ipv6.conf.$IF.disable_ipv6 = 0
# Host behaviour on the LAN port, although all.forwarding is on for Tailscale; accept_ra
# 2 keeps reading router adverts if something turns forwarding back on.
net.ipv6.conf.$IF.forwarding = 0
net.ipv6.conf.$IF.accept_ra = 2
# Take the HomePods' routes to the Thread network (a /64 each)...
net.ipv6.conf.$IF.accept_ra_rt_info_max_plen = 64
# ...but never an IPv6 default route: there is no IPv6 internet, and one would make
# outside connections try IPv6 first and stall. Remove this if the ISP adds IPv6.
net.ipv6.conf.$IF.accept_ra_defrtr = 0
# ufw's connection tracking forgets a quiet UDP flow after 120 s; Matter devices can
# report minutes apart. nf_conntrack is loaded at boot (modules-load.d) so this applies.
net.netfilter.nf_conntrack_udp_timeout_stream = 3600
EOF
echo nf_conntrack > "$MODULE"
echo '--- settings'
sysctl -p "$CONF"
echo '--- firewall: local IPv6 only (Thread/ULA and link-local) on the LAN port'
ufw allow in on $IF from fd00::/8 comment 'Thread and Matter via the HomePods'
ufw allow in on $IF from fe80::/10 comment 'IPv6 link-local: mDNS, Matter'
echo '--- waiting up to 60 s for a HomePod to advertise the Thread route'
for _ in $(seq 30); do
  ip -6 route show dev $IF proto ra | grep -q . && break
  sleep 2
done
ip -6 addr show dev $IF | grep inet6
ip -6 route show dev $IF | grep -v '^fe80' || echo 'No Thread route yet.'
echo 'Done.'
