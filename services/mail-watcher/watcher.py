#!/usr/bin/env python3
import argparse
import email
import json
import re
import sys
import time
import urllib.request

from common import (
    OTP_MIN_AGE_SECONDS,
    clean_snippet,
    decode_mime_header,
    extract_sender_email,
    fire_rfc8058_unsubscribe,
    get_db,
    ha_notify,
    imap_connect,
    imap_ensure_folder,
    imap_move_uid,
    is_hard_allowlisted,
    is_pure_otp_subject,
    is_safe_subject,
    load_env,
    parse_message_timestamp,
    parse_one_click_unsubscribe,
    scrub_codes,
)


def classify_email(env, sender, subject, has_list_unsub, snippet):
    payload = json.dumps(
        {
            "from": sender,
            "subject": subject,
            "has_list_unsubscribe": bool(has_list_unsub),
            "snippet": snippet,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        env["CLASSIFIER_URL"],
        data=payload,
        headers={
            "Authorization": "Bearer " + env["CLASSIFIER_TOKEN"],
            "Content-Type": "application/json",
            "User-Agent": "HomelabMailWatcher/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def process_expired_pending(conn):
    now = int(time.time())
    rows = conn.execute(
        "SELECT * FROM pending_actions WHERE status = ? AND auto_unsub_at <= ?",
        ("pending", now),
    ).fetchall()
    processed = 0
    for r in rows:
        sender = r["sender"]
        wl = conn.execute("SELECT 1 FROM whitelist WHERE sender = ?", (sender,)).fetchone()
        if wl or is_hard_allowlisted(sender):
            conn.execute(
                "UPDATE pending_actions SET status = ?, resolved_at = ? WHERE id = ?",
                ("skipped_whitelisted", now, r["id"]),
            )
            conn.commit()
            continue
        conn.execute(
            "INSERT OR IGNORE INTO blocklist(sender, added_at) VALUES (?, ?)",
            (sender, now),
        )
        ok, info = fire_rfc8058_unsubscribe(
            conn, sender, r["unsub_url"], bool(r["is_one_click"])
        )
        new_status = "auto_unsubscribed" if ok else "auto_blocked"
        conn.execute(
            "UPDATE pending_actions SET status = ?, resolved_at = ? WHERE id = ?",
            (new_status, now, r["id"]),
        )
        conn.execute(
            "INSERT INTO events(ts, kind, sender, detail) VALUES (?, ?, ?, ?)",
            (now, new_status, sender, info),
        )
        conn.commit()
        processed += 1
    return processed


def cleanup_expired_otps(M, conn, trash_folder, min_age_secs=OTP_MIN_AGE_SECONDS, dry_run=False):
    typ, _ = M.select('"INBOX"', readonly=dry_run)
    if typ != "OK":
        return (0, 0)
    typ, data = M.uid("SEARCH", None, "ALL")
    if typ != "OK" or not data or not data[0]:
        return (0, 0)

    uids = [u.decode() for u in data[0].split()]
    if not uids:
        return (0, 0)

    now = time.time()
    trashed = 0
    fresh_otps = 0

    # Batch fetch headers + INTERNALDATE (never marks \Seen)
    for i in range(0, len(uids), 50):
        batch = uids[i : i + 50]
        typ, fdata = M.uid(
            "FETCH",
            ",".join(batch),
            "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])",
        )
        if typ != "OK" or not fdata:
            continue
        for item in fdata:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta = item[0].decode("latin1", errors="ignore")
            m_uid = re.search(r"UID\s+(\d+)", meta)
            if not m_uid:
                continue
            uid = m_uid.group(1)
            m_dt = re.search(r'INTERNALDATE\s+"([^"]+)"', meta)
            idate = m_dt.group(1) if m_dt else ""
            msg = email.message_from_bytes(item[1])
            sender = extract_sender_email(msg.get("From", ""))
            subject = decode_mime_header(msg.get("Subject", ""))
            if not is_pure_otp_subject(subject):
                continue

            ts = parse_message_timestamp(idate, msg.get("Date", ""))
            if ts is None:
                continue
            age = now - ts
            safe_subj = scrub_codes(subject)[:90]
            if age < min_age_secs:
                fresh_otps += 1
                if dry_run:
                    print(f"  [OTP-FRESH KEEP] uid={uid} age={age/3600:.2f}h (<1h) from={sender} subj={safe_subj}")
                continue

            if dry_run:
                print(f"  [OTP-EXPIRED WOULD TRASH] uid={uid} age={age/3600:.2f}h from={sender} subj={safe_subj}")
                trashed += 1
            else:
                if imap_move_uid(M, uid, trash_folder):
                    trashed += 1
                    conn.execute(
                        "INSERT INTO events(ts, kind, sender, detail) VALUES (?, ?, ?, ?)",
                        (int(now), "otp_expired_trashed", sender, safe_subj),
                    )
                    conn.commit()
    return (trashed, fresh_otps)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run-otp", action="store_true", help="Only preview expired OTP matches without moving anything")
    args = ap.parse_args()

    env = load_env()
    conn = get_db()
    noise_folder = env.get("NOISE_FOLDER", "Filtered-Noise")
    trash_folder = env.get("TRASH_FOLDER", "Deleted Messages")
    grace_secs = int(env.get("GRACE_HOURS", "24")) * 3600
    otp_age_secs = int(env.get("OTP_MIN_AGE_SECONDS", str(OTP_MIN_AGE_SECONDS)))

    M = imap_connect(env)
    try:
        if args.dry_run_otp:
            print(f"Dry-run expired OTP scan (threshold={otp_age_secs/3600:.1f}h, trash={trash_folder}):")
            would_trash, fresh = cleanup_expired_otps(M, conn, trash_folder, otp_age_secs, dry_run=True)
            print(f"Summary: would_trash={would_trash}, fresh_kept={fresh}")
            return

        created = imap_ensure_folder(M, noise_folder)
        if created:
            print(f"Created IMAP folder: {noise_folder}")

        typ, _ = M.select('"INBOX"')
        if typ != "OK":
            raise RuntimeError("Failed to select INBOX")

        typ, data = M.uid("SEARCH", None, "ALL")
        if typ != "OK":
            raise RuntimeError("UID SEARCH ALL failed")

        uids = [u.decode() for u in (data[0].split() if data and data[0] else [])]
        now = int(time.time())

        baseline_done = conn.execute(
            "SELECT value FROM meta WHERE key = ?", ("baseline_done",)
        ).fetchone()
        if not baseline_done:
            conn.executemany(
                "INSERT OR IGNORE INTO seen_uids(uid, seen_at) VALUES (?, ?)",
                [(u, now) for u in uids],
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("baseline_done", str(now)),
            )
            conn.commit()
            print(f"Baseline initialized: {len(uids)} existing INBOX UIDs recorded; folder={noise_folder}")
            return

        seen_rows = conn.execute("SELECT uid FROM seen_uids").fetchall()
        seen_set = {r["uid"] for r in seen_rows}
        new_uids = [u for u in uids if u not in seen_set]

        filtered_cnt = 0
        kept_cnt = 0

        for uid in new_uids:
            try:
                typ, fdata = M.uid("FETCH", uid, "(BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0.4096>)")
                if typ != "OK" or not fdata:
                    continue
                hdr_bytes = b""
                txt_bytes = b""
                for item in fdata:
                    if isinstance(item, tuple) and len(item) >= 2:
                        meta_str = item[0].decode("latin1", errors="ignore").upper()
                        if "HEADER" in meta_str:
                            hdr_bytes = item[1]
                        elif "TEXT" in meta_str:
                            txt_bytes = item[1]

                msg = email.message_from_bytes(hdr_bytes)
                sender = extract_sender_email(msg.get("From", ""))
                subject = decode_mime_header(msg.get("Subject", ""))
                message_id = (msg.get("Message-ID") or "").strip()
                list_unsub = msg.get("List-Unsubscribe", "") or ""
                list_unsub_post = msg.get("List-Unsubscribe-Post", "") or ""
                precedence = (msg.get("Precedence", "") or "").strip().lower()
                unsub_url, is_one_click = parse_one_click_unsubscribe(list_unsub, list_unsub_post)

                conn.execute(
                    "INSERT OR IGNORE INTO seen_uids(uid, seen_at) VALUES (?, ?)",
                    (uid, now),
                )
                conn.commit()

                # 1. Hard allowlist & user whitelist
                in_wl = conn.execute(
                    "SELECT 1 FROM whitelist WHERE sender = ?", (sender,)
                ).fetchone()
                if in_wl or is_hard_allowlisted(sender):
                    kept_cnt += 1
                    continue

                # 2. Subject safety keywords
                if is_safe_subject(subject):
                    kept_cnt += 1
                    continue

                # 3. Blocklist
                in_bl = conn.execute(
                    "SELECT 1 FROM blocklist WHERE sender = ?", (sender,)
                ).fetchone()
                if in_bl:
                    if imap_move_uid(M, uid, noise_folder):
                        filtered_cnt += 1
                        conn.execute(
                            "INSERT INTO events(ts, kind, sender, detail) VALUES (?, ?, ?, ?)",
                            (now, "blocklist_filtered", sender, subject[:100]),
                        )
                        conn.commit()
                        if is_one_click:
                            fire_rfc8058_unsubscribe(conn, sender, unsub_url, True)
                    continue

                # 4. Require bulk/list indicator for unknown senders
                is_bulk = bool(list_unsub.strip()) or precedence in ("bulk", "list")
                if not is_bulk:
                    kept_cnt += 1
                    continue

                # 5. AI tie-breaker
                snippet = clean_snippet(txt_bytes)
                try:
                    res = classify_email(env, sender, subject, bool(list_unsub.strip()), snippet)
                except Exception as ce:
                    print(f"Classifier error for {sender} (failing open -> keep): {ce}", file=sys.stderr)
                    kept_cnt += 1
                    continue

                verdict = str(res.get("verdict", "keep")).lower()
                try:
                    conf = float(res.get("confidence", 0.0))
                except Exception:
                    conf = 0.0
                reason = str(res.get("reason", ""))[:180]

                if verdict == "noise" and conf >= 0.80:
                    if imap_move_uid(M, uid, noise_folder):
                        filtered_cnt += 1
                        cur = conn.execute(
                            """
                            INSERT INTO pending_actions(
                                uid, sender, subject, message_id, unsub_url,
                                is_one_click, confidence, reason, status,
                                created_at, auto_unsub_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                uid,
                                sender,
                                subject[:200],
                                message_id,
                                unsub_url,
                                1 if is_one_click else 0,
                                conf,
                                reason,
                                "pending",
                                now,
                                now + grace_secs,
                            ),
                        )
                        row_id = cur.lastrowid
                        conn.execute(
                            "INSERT INTO events(ts, kind, sender, detail) VALUES (?, ?, ?, ?)",
                            (now, "ai_filtered", sender, f"conf={conf:.2f} {subject[:80]}"),
                        )
                        conn.commit()

                        ha_notify(
                            env,
                            title="Filtered promo",
                            message=f"{sender}\n{subject[:120]}\nMoved to {noise_folder}. Auto-unsub in 24h unless kept.",
                            tag=f"mail_watcher_{row_id}",
                            actions=[
                                {"action": f"MAIL_KEEP_{row_id}", "title": "Keep & Whitelist"},
                                {"action": f"MAIL_UNSUB_{row_id}", "title": "Unsubscribe Now"},
                            ],
                        )
                else:
                    kept_cnt += 1
            except Exception as e:
                print(f"Error processing UID {uid}: {e}", file=sys.stderr)

        expired = process_expired_pending(conn)
        otp_trashed, otp_fresh = cleanup_expired_otps(M, conn, trash_folder, otp_age_secs, dry_run=False)
        print(
            f"Run complete: new={len(new_uids)} filtered={filtered_cnt} kept={kept_cnt} expired_processed={expired} otp_trashed={otp_trashed} otp_fresh={otp_fresh}"
        )
    finally:
        try:
            M.logout()
        except Exception:
            pass
        conn.close()


if __name__ == "__main__":
    main()
