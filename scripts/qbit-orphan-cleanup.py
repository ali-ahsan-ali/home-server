#!/usr/bin/env python3
"""Safely remove orphaned torrents from qBittorrent (deleted from Jellyfin/Arr).

A torrent is deleted ONLY when ALL safety gates pass:
  1. Completed (progress >= 1.0, seeding/stopped state, never active downloads).
  2. 100% orphaned: every file > 1 MB under content_path has st_nlink == 1
     (no remaining hardlink in /ssd/media-server/data/media).
  3. Zero Hit-and-Run risk:
       - Private / TorrentDay torrents require ratio >= 1.0 OR seeding_time >= 73h.
       - Public torrents require stoppedUP OR seeding_time >= 10m.
  4. Bonus Points guard: never drops active TorrentDay seeders below MIN_TD_SEEDERS (20).

Usage:
  qbit-orphan-cleanup.py --dry-run   # Print what would be deleted
  qbit-orphan-cleanup.py --apply     # Delete eligible orphans and log results
"""

import argparse
import datetime
import http.cookiejar
import json
import os
import sqlite3
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Australia/Sydney")
SONARR_DB = "/opt/docker/.config/sonarr/sonarr.db"
QBIT_BASE = "http://127.0.0.1:9090"
CONTAINER_PREFIX = "/data/"
HOST_PREFIX = "/ssd/media-server/data/"
MIN_FILE_BYTES = 1_000_000  # 1 MB
PRIVATE_MIN_SEED_HOURS = 73.0  # 1h safety buffer over TorrentDay's 72h rule
PUBLIC_MIN_SEED_SECONDS = 600  # 10 min
MIN_TD_SEEDERS = 20  # Keep well above TD's Bonus Points cap
TD_HOSTS = ("td-peers", "jumbohost", "torrentday")
COMPLETED_STATES = {"stoppedUP", "stalledUP", "uploading", "forcedUP", "queuedUP", "pausedUP"}
ACTIVE_SEED_STATES = {"stalledUP", "uploading", "forcedUP"}


def get_qbit_opener():
    con = sqlite3.connect(f"file:{SONARR_DB}?mode=ro", uri=True)
    cur = con.cursor()
    cur.execute("SELECT Settings FROM DownloadClients WHERE Implementation='QBittorrent' LIMIT 1")
    row = cur.fetchone()
    con.close()
    if not row:
        raise RuntimeError("QBittorrent credentials not found in Sonarr DB")
    cfg = json.loads(row[0])
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    data = urllib.parse.urlencode({
        "username": cfg.get("username", ""),
        "password": cfg.get("password", ""),
    }).encode()
    req = urllib.request.Request(
        f"{QBIT_BASE}/api/v2/auth/login",
        data=data,
        headers={"Referer": QBIT_BASE, "Origin": QBIT_BASE},
    )
    resp = opener.open(req, timeout=10)
    if resp.status not in (200, 204):
        raise RuntimeError(f"qBittorrent login failed: HTTP {resp.status}")
    return opener


def is_td_tracker(tracker: str) -> bool:
    low = (tracker or "").lower()
    return any(h in low for h in TD_HOSTS)


def check_orphan_status(content_path: str):
    """Return ('orphan'|'hardlinked'|'missing'|'empty', file_count, total_bytes)."""
    if not content_path or not content_path.startswith(CONTAINER_PREFIX):
        return ("missing", 0, 0)
    host_path = HOST_PREFIX + content_path[len(CONTAINER_PREFIX):]
    if not os.path.exists(host_path):
        return ("missing", 0, 0)
    if os.path.isfile(host_path):
        st = os.lstat(host_path)
        if st.st_nlink > 1:
            return ("hardlinked", 1, st.st_size)
        return ("orphan", 1, st.st_size)

    checked = 0
    total_sz = 0
    for dp, _, fns in os.walk(host_path):
        for fn in fns:
            fp = os.path.join(dp, fn)
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if not os.path.isfile(fp):
                continue
            if st.st_size >= MIN_FILE_BYTES:
                checked += 1
                total_sz += st.st_size
                if st.st_nlink > 1:
                    return ("hardlinked", checked, total_sz)
    if checked == 0:
        return ("empty", 0, 0)
    return ("orphan", checked, total_sz)


def is_private_torrent(opener, torrent: dict) -> bool:
    if is_td_tracker(torrent.get("tracker", "")):
        return True
    try:
        props = json.loads(
            opener.open(f"{QBIT_BASE}/api/v2/torrents/properties?hash={torrent['hash']}", timeout=10).read()
        )
        if props.get("is_private") is True:
            return True
    except Exception:
        # Fail closed: if we can't verify, treat unknown as private
        return True
    return False


def main():
    parser = argparse.ArgumentParser(description="Clean orphaned qBittorrent torrents safely.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="List eligible orphans without deleting")
    mode.add_argument("--apply", action="store_true", help="Delete eligible orphans and their files")
    args = parser.parse_args()

    now = datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
    opener = get_qbit_opener()
    torrents = json.loads(opener.open(f"{QBIT_BASE}/api/v2/torrents/info", timeout=15).read())

    # Count active TD seeders up front to enforce Bonus Points guard
    active_td_count = sum(
        1 for t in torrents
        if is_td_tracker(t.get("tracker", "")) and t.get("state") in ACTIVE_SEED_STATES
    )

    eligible = []
    skipped_hnr = []
    skipped_bp = []

    for t in torrents:
        st = t.get("state", "")
        if st not in COMPLETED_STATES or float(t.get("progress", 0)) < 1.0:
            continue
        status, _, _ = check_orphan_status(t.get("content_path", ""))
        if status != "orphan":
            continue

        seed_sec = t.get("seeding_time", 0) or 0
        seed_h = seed_sec / 3600.0
        ratio = float(t.get("ratio", 0) or 0)
        size_gb = (t.get("size", 0) or 0) / 1e9
        priv = is_private_torrent(opener, t)
        td = is_td_tracker(t.get("tracker", ""))

        if priv:
            if ratio < 1.0 and seed_h < PRIVATE_MIN_SEED_HOURS:
                skipped_hnr.append((t["name"][:55], round(seed_h, 1), round(ratio, 2)))
                continue
        else:
            if st != "stoppedUP" and seed_sec < PUBLIC_MIN_SEED_SECONDS:
                skipped_hnr.append((t["name"][:55], round(seed_h, 1), round(ratio, 2)))
                continue

        if td and st in ACTIVE_SEED_STATES:
            if active_td_count <= MIN_TD_SEEDERS:
                skipped_bp.append(t["name"][:55])
                continue
            active_td_count -= 1

        eligible.append({
            "hash": t["hash"],
            "name": t["name"],
            "size_gb": size_gb,
            "seed_h": seed_h,
            "ratio": ratio,
            "kind": "TD" if td else ("PRIV" if priv else "PUB"),
            "state": st,
        })

    total_gb = sum(x["size_gb"] for x in eligible)
    tag = "DRY-RUN" if args.dry_run else "APPLY"
    print(f"[{now}] {tag}: eligible={len(eligible)} ({total_gb:.2f} GB) | skipped_hnr={len(skipped_hnr)} | skipped_bp_floor={len(skipped_bp)} | td_seeders_after={active_td_count}")
    for x in sorted(eligible, key=lambda r: -r["size_gb"]):
        print(f"  - [{x['kind']:4s}] {x['size_gb']:5.2f}GB seed={x['seed_h']:5.1f}h ratio={x['ratio']:4.2f} ({x['state']}) | {x['name'][:65]}")
    for s in skipped_hnr:
        print(f"  (kept for H&R: seed={s[1]}h ratio={s[2]} | {s[0]})")

    if args.apply and eligible:
        hashes = "|".join(x["hash"] for x in eligible)
        data = urllib.parse.urlencode({"hashes": hashes, "deleteFiles": "true"}).encode()
        req = urllib.request.Request(
            f"{QBIT_BASE}/api/v2/torrents/delete",
            data=data,
            headers={"Referer": QBIT_BASE, "Origin": QBIT_BASE},
        )
        opener.open(req, timeout=30)
        print(f"[{now}] Deleted {len(eligible)} orphaned torrents (~{total_gb:.2f} GB reclaimed).")


if __name__ == "__main__":
    main()
