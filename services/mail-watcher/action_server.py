#!/usr/bin/env python3
import hmac
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from common import (
    fire_rfc8058_unsubscribe,
    get_db,
    ha_notify,
    imap_connect,
    imap_move_uid,
    load_env,
)

ACTION_RE = re.compile(r"^MAIL_(KEEP|UNSUB)_(\d+)$")


def move_back_to_inbox(env, message_id, sender):
    noise_folder = env.get("NOISE_FOLDER", "Filtered-Noise")
    M = imap_connect(env)
    try:
        typ, _ = M.select(f'"{noise_folder}"')
        if typ != "OK":
            return False
        uids = []
        if message_id:
            clean_mid = message_id.replace('"', "")
            typ, data = M.uid("SEARCH", None, "HEADER", "Message-ID", f'"{clean_mid}"')
            if typ == "OK" and data and data[0]:
                uids = [u.decode() for u in data[0].split()]
        if not uids and sender:
            typ, data = M.uid("SEARCH", None, "FROM", f'"{sender}"')
            if typ == "OK" and data and data[0]:
                uids = [data[0].split()[-1].decode()]
        moved = False
        for uid in uids:
            if imap_move_uid(M, uid, "INBOX"):
                moved = True
        return moved
    finally:
        try:
            M.logout()
        except Exception:
            pass


def handle_action(env, action_str):
    m = ACTION_RE.match((action_str or "").strip())
    if not m:
        return (400, {"error": "invalid action format"})
    verb, row_id = m.group(1), int(m.group(2))

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM pending_actions WHERE id = ?", (row_id,)
        ).fetchone()
        if not row:
            return (404, {"error": "pending action not found"})
        sender = row["sender"]
        now = int(time.time())

        if verb == "KEEP":
            conn.execute(
                "INSERT OR IGNORE INTO whitelist(sender, added_at) VALUES (?, ?)",
                (sender, now),
            )
            conn.execute("DELETE FROM blocklist WHERE sender = ?", (sender,))
            conn.execute(
                "UPDATE pending_actions SET status = ?, resolved_at = ? WHERE id = ?",
                ("kept", now, row_id),
            )
            conn.execute(
                "INSERT INTO events(ts, kind, sender, detail) VALUES (?, ?, ?, ?)",
                (now, "kept_whitelisted", sender, row["subject"][:100]),
            )
            conn.commit()
            restored = False
            try:
                restored = move_back_to_inbox(env, row["message_id"], sender)
            except Exception as e:
                print(f"Restore error for {sender}: {e}", file=sys.stderr)
            ha_notify(
                env,
                title="Mail Watcher",
                message=f"Whitelisted {sender}" + (" and moved back to INBOX." if restored else "."),
                tag=f"mail_watcher_{row_id}",
            )
            return (200, {"ok": True, "action": "kept", "sender": sender, "restored": restored})

        else:
            conn.execute(
                "INSERT OR IGNORE INTO blocklist(sender, added_at) VALUES (?, ?)",
                (sender, now),
            )
            conn.execute("DELETE FROM whitelist WHERE sender = ?", (sender,))
            ok, info = fire_rfc8058_unsubscribe(
                conn, sender, row["unsub_url"], bool(row["is_one_click"])
            )
            new_status = "unsubscribed" if ok else "blocked"
            conn.execute(
                "UPDATE pending_actions SET status = ?, resolved_at = ? WHERE id = ?",
                (new_status, now, row_id),
            )
            conn.execute(
                "INSERT INTO events(ts, kind, sender, detail) VALUES (?, ?, ?, ?)",
                (now, f"manual_{new_status}", sender, info),
            )
            conn.commit()
            msg = (
                f"Unsubscribed & blocked {sender}."
                if ok
                else f"Blocked {sender} (no one-click unsubscribe header; future mail auto-filtered)."
            )
            ha_notify(
                env,
                title="Mail Watcher",
                message=msg,
                tag=f"mail_watcher_{row_id}",
            )
            return (200, {"ok": True, "action": new_status, "sender": sender, "unsub_info": info})
    finally:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write(f"[action_server] {self.address_string()} - {fmt % args}\n")

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/action":
            self._send(404, {"error": "not found"})
            return
        env = load_env()
        auth = self.headers.get("Authorization", "")
        expected = "Bearer " + env.get("ACTION_TOKEN", "")
        if not expected or not hmac.compare_digest(auth, expected):
            self._send(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(length, 8192))
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(400, {"error": "invalid json"})
            return
        code, resp = handle_action(env, data.get("action", ""))
        self._send(code, resp)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 8789), Handler)
    print("mail-watcher action_server listening on 127.0.0.1:8789", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
