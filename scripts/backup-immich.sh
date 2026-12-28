#!/usr/bin/env bash
# Nightly 2nd-drive (nvme0n1) + optional offsite Backblaze B2 (restic) backup for Immich.
# Copy 1: /ssd/immich/library (live on SATA SSD)
# Copy 2: /home/user/immich-backups/borg (Borg versioned snapshots on internal NVMe)
# Copy 3: Backblaze B2 via restic (auto-enabled once /home/user/bin/immich-b2.env exists)
set -uo pipefail

LOCK="/tmp/backup-immich.lock"
exec 9>"$LOCK"
flock -n 9 || { echo "backup-immich already running"; exit 0; }

LOG="/home/user/immich-backups/backup.log"
DB_DUMP="/home/user/immich-backups/immich-db.sql.gz"
BORG_LOCAL="/home/user/immich-backups/borg"
B2_ENV="/home/user/bin/immich-b2.env"
NOTIFY_URL="$(grep -E '^NOTIFY_WEBHOOK_URL=' /home/user/server/media-server/.env 2>/dev/null | cut -d= -f2- || true)"

notify_fail() {
  [ -n "$NOTIFY_URL" ] && curl -fsS -m 15 \
    -H "Title: Immich backup failed" \
    -H "Priority: high" \
    -H "Tags: warning" \
    -d "$1" "$NOTIFY_URL" >/dev/null || true
}

rc=0
echo "=== $(date -Is) start ==="

# 1. Dump Postgres cleanly
if docker exec immich_postgres pg_dumpall --clean --if-exists --username=postgres | gzip > "${DB_DUMP}.tmp"; then
  mv -f "${DB_DUMP}.tmp" "$DB_DUMP"
else
  rm -f "${DB_DUMP}.tmp"
  echo "ERROR: Postgres dump failed"
  notify_fail "Immich Postgres pg_dumpall failed on $(hostname)"
  exit 1
fi

# 2. Copy 2: Local 2nd-drive Borg backup on nvme0n1 (excludes regenerable thumbs/encoded-video)
export BORG_REPO="$BORG_LOCAL"
export BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes
borg create --stats --compression auto,zstd \
  --exclude '/ssd/immich/library/thumbs/*' \
  --exclude '/ssd/immich/library/encoded-video/*' \
  ::"immich-{now:%Y-%m-%dT%H:%M}" \
  /ssd/immich/library "$DB_DUMP" /home/user/server/immich-app/docker-compose.yml || rc=$?

if [ "$rc" -eq 0 ] || [ "$rc" -eq 1 ]; then
  borg prune --keep-daily=7 --keep-weekly=4 --keep-monthly=6 || true
  borg compact || true
else
  echo "ERROR: Local Borg backup failed (rc=$rc)"
  notify_fail "Immich local 2nd-drive Borg backup failed (rc=$rc)"
fi

# 3. Copy 3: Optional encrypted offsite backup to Backblaze B2 via restic
if [ -f "$B2_ENV" ]; then
  echo "--- Offsite Backblaze B2 (restic) ---"
  set -a
  # shellcheck disable=SC1090
  source "$B2_ENV"
  set +a
  b2_rc=0
  /home/user/bin/restic backup \
    --exclude '/ssd/immich/library/thumbs' \
    --exclude '/ssd/immich/library/encoded-video' \
    /ssd/immich/library "$DB_DUMP" /home/user/server/immich-app/docker-compose.yml || b2_rc=$?
  if [ "$b2_rc" -eq 0 ]; then
    /home/user/bin/restic forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune || true
  else
    echo "ERROR: Offsite B2 restic backup failed (rc=$b2_rc)"
    notify_fail "Immich offsite Backblaze B2 backup failed (rc=$b2_rc)"
    rc=$b2_rc
  fi
fi

echo "=== $(date -Is) done (rc=$rc) ==="
exit "$rc"
