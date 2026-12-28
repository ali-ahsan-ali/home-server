#!/usr/bin/env bash
# Quiet Friday 18:00 AEDT ops digest + 30-min Home Assistant .server-health.json refresher.
# Usage:
#   weekly-ops-digest.sh --refresh-health   # Atomically updates /opt/docker/.config/homeassistant/.server-health.json
#   weekly-ops-digest.sh --dry-run          # Prints the weekly digest without sending to ntfy
#   weekly-ops-digest.sh                    # Refreshes .server-health.json and sends low-priority digest to ntfy
set -euo pipefail

MODE="${1:-send}"
HEALTH_JSON="/opt/docker/.config/homeassistant/.server-health.json"
BACKUP_LOG="/ssd/backups/backup.log"

refresh_health_json() {
  python3 - "$BACKUP_LOG" "$HEALTH_JSON" <<'PY'
import json
import os
import re
import sys
import tempfile
from datetime import datetime

log_path, out_path = sys.argv[1], sys.argv[2]
last_rc = None
last_iso = None
if os.path.exists(log_path):
    pat = re.compile(r"^===\s+(\S+)\s+done\s+\(rc=(\d+)\)")
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pat.match(line)
            if m:
                last_iso = m.group(1)
                last_rc = int(m.group(2))

st = os.statvfs("/ssd")
used_bytes = (st.f_blocks - st.f_bfree) * st.f_frsize
avail_bytes = st.f_bavail * st.f_frsize
denom = used_bytes + avail_bytes
ssd_pct = int((used_bytes * 100 + denom - 1) // denom) if denom > 0 else 0
ssd_free_gb = round(avail_bytes / (1024 ** 3), 1)

reboot_req = os.path.exists("/var/run/reboot-required")
reboot_pkgs = 0
if os.path.exists("/var/run/reboot-required.pkgs"):
    with open("/var/run/reboot-required.pkgs", "r", encoding="utf-8", errors="replace") as f:
        reboot_pkgs = sum(1 for ln in f if ln.strip())

payload = {
    "last_backup_rc": last_rc if last_rc is not None else -1,
    "last_backup_iso": last_iso or "",
    "last_backup_status": "ok" if last_rc == 0 else ("unknown" if last_rc is None else "error"),
    "ssd_pct": ssd_pct,
    "ssd_free_gb": ssd_free_gb,
    "reboot_required": reboot_req,
    "reboot_pkgs": reboot_pkgs,
    "updated_iso": datetime.now().astimezone().isoformat(timespec="seconds"),
}

out_dir = os.path.dirname(out_path)
if os.path.isdir(out_dir):
    fd, tmp_path = tempfile.mkstemp(prefix=".server-health.", suffix=".tmp", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        os.chmod(tmp_path, 0o644)
        if os.geteuid() == 0:
            os.chown(tmp_path, 1000, 1000)
        os.replace(tmp_path, out_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
PY
}

refresh_health_json
[ "$MODE" = "--refresh-health" ] && exit 0

summary=$(python3 - "$HEALTH_JSON" <<'PY'
import json
import os
import subprocess
import sys

with open(sys.argv[1], "r", encoding="utf-8") as f:
    h = json.load(f)

st_root = os.statvfs("/")
root_used = (st_root.f_blocks - st_root.f_bfree) * st_root.f_frsize
root_avail = st_root.f_bavail * st_root.f_frsize
root_pct = int((root_used * 100 + (root_used + root_avail) - 1) // (root_used + root_avail))
root_free_gb = round(root_avail / (1024 ** 3), 1)

temp_c = "?"
try:
    with open("/sys/class/thermal/thermal_zone0/temp", "r") as tf:
        temp_c = f"{int(tf.read().strip()) / 1000:.0f}C"
except Exception:
    pass

ps_out = subprocess.check_output(
    ["docker", "ps", "--format", "{{.Names}}|{{.Status}}"], text=True
).strip().splitlines()
running = len(ps_out)
unhealthy = [ln.split("|")[0] for ln in ps_out if "unhealthy" in ln.lower()]

lines = [
    f"Backup: rc={h['last_backup_rc']} ({h['last_backup_iso'][:16] if h['last_backup_iso'] else 'none'})",
    f"Disks: /ssd {h['ssd_pct']}% ({h['ssd_free_gb']} GiB free) | / {root_pct}% ({root_free_gb} GiB free)",
    f"Containers: {running} running" + (f" (UNHEALTHY: {', '.join(unhealthy)})" if unhealthy else " (all healthy)"),
    f"CPU temp: {temp_c}",
]
if h["reboot_required"]:
    pkgs = []
    if os.path.exists("/var/run/reboot-required.pkgs"):
        with open("/var/run/reboot-required.pkgs") as pf:
            pkgs = [p.strip() for p in pf if p.strip()]
    lines.append(f"Reboot pending: yes ({len(pkgs)} pkg(s): {', '.join(pkgs[:3])})")
else:
    lines.append("Reboot pending: no")


try:
    import sqlite3, time as _t
    _db = "/home/user/mail-watcher/state.db"
    if os.path.exists(_db):
        _c = sqlite3.connect(_db)
        _since = int(_t.time()) - 7 * 86400
        _filt = _c.execute("SELECT COUNT(*) FROM events WHERE ts >= ? AND kind IN ('blocklist_filtered','ai_filtered')", (_since,)).fetchone()[0]
        _unsub = _c.execute("SELECT COUNT(*) FROM events WHERE ts >= ? AND kind = 'unsubscribed'", (_since,)).fetchone()[0]
        _otps = _c.execute("SELECT COUNT(*) FROM events WHERE ts >= ? AND kind = 'otp_expired_trashed'", (_since,)).fetchone()[0]
        _c.close()
        lines.append(f"Mail watcher (7d): {_filt} filtered, {_unsub} auto-unsubscribed, {_otps} expired OTPs trashed")
except Exception:
    pass

print("\n".join(lines))
PY
)

if [ "$MODE" = "--dry-run" ]; then
  echo "$summary"
  exit 0
fi

NOTIFY_URL=$(grep -E "^NOTIFY_WEBHOOK_URL=" /home/user/server/media-server/.env | cut -d= -f2- || true)
if [ -n "$NOTIFY_URL" ]; then
  curl -fsS -m 15 \
    -H "Title: Weekly Home Server Digest ($(hostname))" \
    -H "Priority: low" \
    -H "Tags: clipboard" \
    -d "$summary" \
    "$NOTIFY_URL" >/dev/null
fi
