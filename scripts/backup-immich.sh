#!/usr/bin/env bash
# Nightly 2nd-drive (nvme0n1) + encrypted offsite restic backup (Cloudflare R2 or Backblaze B2) for Immich.
# Copy 1: /ssd/immich/library (live on SATA SSD)
# Copy 2: /home/user/immich-backups/borg (Borg versioned snapshots on internal NVMe)
# Copy 3: Offsite S3/B2 via restic (auto-enabled once /home/user/bin/immich-r2.env or /home/user/bin/immich-b2.env exists)
set -uo pipefail

LOCK="/tmp/backup-immich.lock"
exec 9>"$LOCK"
flock -n 9 || { echo "backup-immich already running"; exit 0; }

DB_DUMP="/home/user/immich-backups/immich-db.sql.gz"
BORG_LOCAL="/home/user/immich-backups/borg"
R2_ENV="/home/user/bin/immich-r2.env"
B2_ENV="/home/user/bin/immich-b2.env"
R2_WARN_BYTES=$((8 * 1024 * 1024 * 1024)) # 8 GiB heads-up before R2 10 GB free cap
NOTIFY_URL="$(grep -E '^NOTIFY_WEBHOOK_URL=' /home/user/server/media-server/.env 2>/dev/null | cut -d= -f2- || true)"

notify() {
  local title="$1" prio="$2" tags="$3" body="$4"
  [ -n "$NOTIFY_URL" ] && curl -fsS -m 15 \
    -H "Title: $title" \
    -H "Priority: $prio" \
    -H "Tags: $tags" \
    -d "$body" "$NOTIFY_URL" >/dev/null || true
}

notify_fail() { notify "Immich backup failed" "high" "warning" "$1"; }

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

# 3. Copy 3: Encrypted offsite backup via restic (prefers Cloudflare R2; falls back to Backblaze B2)
OFFSITE_ENV=""
OFFSITE_LABEL=""
if [ -f "$R2_ENV" ]; then
  OFFSITE_ENV="$R2_ENV"
  OFFSITE_LABEL="Cloudflare R2"
elif [ -f "$B2_ENV" ]; then
  OFFSITE_ENV="$B2_ENV"
  OFFSITE_LABEL="Backblaze B2"
fi

if [ -n "$OFFSITE_ENV" ]; then
  echo "--- Offsite $OFFSITE_LABEL (restic) ---"
  (
    set -a
    # shellcheck disable=SC1090
    source "$OFFSITE_ENV"
    set +a

    b_rc=0
    /home/user/bin/restic backup \
      --exclude '/ssd/immich/library/thumbs' \
      --exclude '/ssd/immich/library/encoded-video' \
      /ssd/immich/library "$DB_DUMP" /home/user/server/immich-app/docker-compose.yml || b_rc=$?
    if [ "$b_rc" -eq 0 ]; then
      /home/user/bin/restic forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune || b_rc=$?
      /home/user/bin/restic check --read-data-subset=5% || b_rc=$?
    else
      echo "ERROR: Offsite $OFFSITE_LABEL restic backup failed (rc=$b_rc)"
      notify_fail "Immich offsite $OFFSITE_LABEL backup failed (rc=$b_rc)"
    fi

    # 8 GiB free-tier heads-up for Cloudflare R2 (10 GB free cap; B2 is $0.006/GB-mo vs R2 $0.015/GB-mo)
    if [ "$b_rc" -eq 0 ] && [ "$OFFSITE_LABEL" = "Cloudflare R2" ]; then
      raw_bytes=$(/home/user/bin/restic stats --mode raw-data --json 2>/dev/null | python3 -c "import sys,json; print(json.load(sys.stdin).get('total_size',0))" 2>/dev/null || echo 0)
      raw_gib=$(python3 -c "print(f'{${raw_bytes:-0}/(1024**3):.2f}')")
      echo "R2 raw repo size: ${raw_gib} GiB (${raw_bytes} bytes)"
      if [ "${raw_bytes:-0}" -ge "$R2_WARN_BYTES" ]; then
        notify "Immich R2 nearing 10 GB free cap" "default" "floppy_disk" \
          "Immich R2 backup is ${raw_gib} GiB (>= 8 GiB). Free tier ends at 10 GB — consider switching to Backblaze B2 (\$0.006/GB-mo vs R2 \$0.015/GB-mo)."
      fi
    fi
    exit "$b_rc"
  ) || rc=$?
fi

echo "=== $(date -Is) done (rc=$rc) ==="
exit "$rc"
