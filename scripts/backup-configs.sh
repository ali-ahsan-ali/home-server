#!/usr/bin/env bash
# Nightly borg backup of container configs, SQLite snapshots, Portainer volume,
# compose stacks, crontabs, and host configs to /ssd/backups/borg + BorgBase.
# Runs as root (root crontab 03:30): Home Assistant auth, /etc configs, and Tailscale state are root-only.
# Restore: sudo borg list /ssd/backups/borg ; sudo borg extract /ssd/backups/borg::<archive> <path>
set -uo pipefail

export BORG_REPO=/ssd/backups/borg
export BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes
LOG=/ssd/backups/backup.log
SNAP_DIR=/ssd/backups/sqlite-snapshots
# ntfy topic shared with docker-alerts/smartd; any non-zero exit (1 = warning, 2 = error) is pushed there
NOTIFY_URL=$(grep -E "^NOTIFY_WEBHOOK_URL=" /home/user/server/media-server/.env | cut -d= -f2-)

notify() { [ -n "$NOTIFY_URL" ] && curl -fsS -m 10 -H "Title: Backup on $(hostname)" -H "Priority: high" -H "Tags: warning" -d "$1" "$NOTIFY_URL" >/dev/null; }

snapshot_sqlite() {
  local src="$1" dst="$2"
  [ -f "$src" ] || return 0
  rm -f "$dst"
  if ! sqlite3 -cmd ".timeout 30000" "$src" ".backup '$dst'"; then
    echo "WARN: sqlite3 .backup failed for $src"
    return 1
  fi
  chmod 600 "$dst"
  return 0
}

rc=0
{
  echo "=== $(date -Is) start"

  mkdir -p "$SNAP_DIR"
  chmod 700 "$SNAP_DIR"
  snap_rc=0
  snapshot_sqlite "/home/user/server/beszel/data/data.db" "$SNAP_DIR/beszel-data.db" || snap_rc=1
  snapshot_sqlite "/home/user/server/beszel/data/auxiliary.db" "$SNAP_DIR/beszel-auxiliary.db" || snap_rc=1
  snapshot_sqlite "/opt/docker/.config/jellyfin/data/data/jellyfin.db" "$SNAP_DIR/jellyfin.db" || snap_rc=1
  snapshot_sqlite "/opt/docker/.config/jellyseerr/db/db.sqlite3" "$SNAP_DIR/jellyseerr.db" || snap_rc=1
  snapshot_sqlite "/opt/docker/.config/maintainerr/maintainerr.sqlite" "$SNAP_DIR/maintainerr.sqlite" || snap_rc=1
  snapshot_sqlite "/home/user/mail-watcher/state.db" "$SNAP_DIR/mail-watcher-state.db" || snap_rc=1

  PATHS=(
    /opt/docker/.config
    /opt/tsdproxy
    /home/user/server
    /home/user/personal-site
    /home/user/bin
    /home/user/mail-watcher
    /home/user/adguard-dns
    /home/user/foqos-beacon-checker
    /home/user/.config/systemd/user
    /home/user/claude/scripts/tcp_relay.py
    /ssd/backups/sqlite-snapshots
    /var/lib/docker/volumes/portainer_portainer_data/_data
    /var/spool/cron/crontabs
    /etc/sysctl.d
    /etc/docker/daemon.json
    /etc/smartd.conf
    /usr/local/bin/smartd-ntfy
    /etc/ufw
    /etc/fstab
  )
  EXCLUDES=(
    --exclude "/opt/docker/.config/jellyfin/data/transcodes"
    --exclude "/opt/docker/.config/jellyfin/cache"
    --exclude "/opt/tsdproxy/default.old-*"
    --exclude "/opt/tsdproxy/default.failed-attempts*"
    --exclude "*/logs/*" --exclude "*.log" --exclude "*.log.*" --exclude "*/logs.db"
    --exclude "*.db-wal" --exclude "*.db-shm"
    --exclude "*.sqlite-wal" --exclude "*.sqlite-shm"
    --exclude "*.sqlite3-wal" --exclude "*.sqlite3-shm"
    --exclude "/home/user/server/immich"
    --exclude "/home/user/server/home-assistant/Xiaomi-cloud-tokens-extractor"
  )

  borg create --stats --compression zstd "${EXCLUDES[@]}" ::"{hostname}-{now:%Y-%m-%dT%H:%M}" "${PATHS[@]}"
  rc=$?
  [ "$snap_rc" -gt "$rc" ] && rc=$snap_rc
  borg prune --keep-daily 7 --keep-weekly 4 --keep-monthly 6 || rc=$(( rc > 1 ? rc : 2 ))
  borg compact || rc=$(( rc > 1 ? rc : 2 ))

  # Automated 1st-of-month restore & SQLite integrity verification drill
  if [ "$(date +%d)" = "01" ] && [ "$rc" -le 1 ]; then
    echo "--- 1st-of-month restore & SQLite PRAGMA quick_check drill"
    vdir=$(mktemp -d /tmp/borg-verify.XXXXXX)
    latest_arch=$(borg list --last 1 --short 2>/dev/null || true)
    if [ -n "$latest_arch" ] && ( cd "$vdir" && borg extract "::$latest_arch" ssd/backups/sqlite-snapshots opt/docker/.config/homeassistant/.storage/auth ); then
      for vdb in "$vdir"/ssd/backups/sqlite-snapshots/*; do
        [ -f "$vdb" ] || continue
        chk=$(sqlite3 "$vdb" "PRAGMA quick_check;" 2>&1 || echo "FAIL")
        if [ "$chk" != "ok" ]; then
          echo "VERIFY FAIL: $vdb -> $chk"
          rc=2
        fi
      done
      if [ ! -s "$vdir/opt/docker/.config/homeassistant/.storage/auth" ]; then
        echo "VERIFY FAIL: restored Home Assistant .storage/auth missing or empty"
        rc=2
      fi
      [ "$rc" -le 1 ] && echo "monthly restore drill OK ($latest_arch)"
    else
      echo "VERIFY FAIL: borg extract failed for archive ${latest_arch:-<none>}"
      rc=2
    fi
    rm -rf "$vdir"
  fi

  # Off-site copy (encrypted, BorgBase) once borg-offsite.env names the repo.
  OFFSITE_ENV=/home/user/bin/borg-offsite.env
  if [ -f "$OFFSITE_ENV" ] && grep -q "^BORG_OFFSITE_REPO=." "$OFFSITE_ENV"; then
    (
      set -a; . "$OFFSITE_ENV"; set +a
      export BORG_REPO=$BORG_OFFSITE_REPO
      unset BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK
      export BORG_RSH="ssh -i /home/user/.ssh/offsite_ed25519 -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
      echo "--- off-site $BORG_REPO"
      borg create --stats --compression zstd "${EXCLUDES[@]}" ::"{hostname}-{now:%Y-%m-%dT%H:%M}" "${PATHS[@]}"
      orc=$?
      borg prune --keep-daily 7 --keep-weekly 4 --keep-monthly 6 || orc=2
      borg compact || orc=2
      exit $orc
    )
    orc=$?
    [ "$orc" -gt "$rc" ] && rc=$orc
  fi
  echo "=== $(date -Is) done (rc=$rc)"
} >>"$LOG" 2>&1

# Refresh Home Assistant's .server-health.json after the new 'done (rc=...)' line is flushed to $LOG
if [ -x /home/user/bin/weekly-ops-digest.sh ]; then
  /home/user/bin/weekly-ops-digest.sh --refresh-health >/dev/null 2>&1 || true
fi

[ "$rc" -ne 0 ] && notify "borg exited $rc; see $LOG"
exit "$rc"
