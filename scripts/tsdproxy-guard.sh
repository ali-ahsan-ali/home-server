#!/usr/bin/env bash
# Guards tsdproxy against boot DNS races and its false-positive /healthcheck.
# Checks every running container labeled tsdproxy.enable=true against `tailscale status --json`.
set -euo pipefail

COOLDOWN_FILE=/tmp/tsdproxy-guard.last
COOLDOWN_SEC=900
LOG=/home/user/bin/tsdproxy-guard.log
NOTIFY_URL=$(grep -E '^NOTIFY_WEBHOOK_URL=' /home/user/server/media-server/.env 2>/dev/null | cut -d= -f2- || true)

notify() {
  [ -n "$NOTIFY_URL" ] && curl -fsS -m 15 \
    -H "Title: tsdproxy-guard on $(hostname)" \
    -H "Priority: high" \
    -H "Tags: warning" \
    -d "$1" "$NOTIFY_URL" >/dev/null 2>&1 || true
}

check_offline() {
  python3 - <<'PY'
import json, subprocess, sys
names = subprocess.check_output(
    ["docker", "ps", "--filter", "label=tsdproxy.enable=true", "--format", "{{.Label \"tsdproxy.name\"}}"],
    text=True,
).splitlines()
expected = sorted({n.strip() for n in names if n.strip()})
if not expected:
    print("OK:0")
    sys.exit(0)
st = json.loads(subprocess.check_output(["tailscale", "status", "--json"], text=True))
online = {}
for p in st.get("Peer", {}).values():
    hn = (p.get("HostName") or "").strip()
    if hn:
        online[hn] = bool(p.get("Online"))
offline = [n for n in expected if not online.get(n, False)]
if offline:
    print(f"OFFLINE:{len(expected)}:" + ",".join(offline))
    sys.exit(1)
print(f"OK:{len(expected)}")
PY
}

# Confirm Tailscale API DNS resolves before blaming tsdproxy (avoid thrashing on ISP outage)
if ! python3 -c "import socket; socket.getaddrinfo('api.tailscale.com', 443)" >/dev/null 2>&1; then
  echo "$(date -Is) SKIP: api.tailscale.com DNS unavailable" >> "$LOG"
  exit 0
fi

if out=$(check_offline); then
  if [ "${1:-}" = "--verbose" ]; then echo "$out"; fi
  exit 0
fi

# Second check after 15s to avoid flapping on transient container restarts
sleep 15
if out=$(check_offline); then
  if [ "${1:-}" = "--verbose" ]; then echo "$out (recovered)"; fi
  exit 0
fi

now=$(date +%s)
last=$(cat "$COOLDOWN_FILE" 2>/dev/null || echo 0)
if [ $((now - last)) -lt "$COOLDOWN_SEC" ]; then
  echo "$(date -Is) COOLDOWN: $out" >> "$LOG"
  exit 0
fi

echo "$now" > "$COOLDOWN_FILE"
msg="tsdproxy peers offline ($out); restarting tsdproxy."
echo "$(date -Is) RESTART: $msg" >> "$LOG"
docker restart tsdproxy >/dev/null 2>&1 || true
notify "$msg"
