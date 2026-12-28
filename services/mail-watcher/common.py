import email
import email.header
import email.utils
import html
import imaplib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import time
import urllib.parse
import urllib.request

BASE_DIR = "/home/user/mail-watcher"
ENV_PATH = os.path.join(BASE_DIR, ".env")
DB_PATH = os.path.join(BASE_DIR, "state.db")

HARD_ALLOW_DOMAINS = {
    # Add banks, brokers, government, and critical services to never filter.
    "example-bank.com",
    "google.com",
    "apple.com",
    "icloud.com",
}

HARD_ALLOW_EMAILS = {
    # Add exact sender addresses to always keep in INBOX.
    "vip@example.com",
}

PRESEEDED_BLOCKLIST = [
    # Optional known marketing/newsletter sender addresses to auto-filter.
    "promo@marketing.example.com",
]

SAFE_SUBJECT_PATTERNS = [
    r"\botp\b",
    r"\bverification\s+code\b",
    r"\bsecurity\s+alert\b",
    r"\bdata\s+breach\b",
    r"\binvoice\b",
    r"\breceipt\b",
    r"\btax\b",
    r"\bappointment\b",
    r"\bbooking\s+confirmation\b",
    r"\bitinerary\b",
    r"\bboarding\s+pass\b",
    r"\bcontract\b",
    r"\bstrata\b",
    r"\bpasscode\b",
    r"\b2fa\b",
    r"\bone[- ]time\s+(code|password)\b",
    r"\bsign[- ]in\s+code\b",
    r"\blogin\s+code\b",
]
SAFE_SUBJECT_RE = re.compile("|".join(SAFE_SUBJECT_PATTERNS), re.IGNORECASE)

OTP_MIN_AGE_SECONDS = 3600  # 1 hour

OTP_EXCLUDE_RE = re.compile(
    "|".join([
        r"security\s+(alert|notice|warning)",
        r"data\s+breach",
        r"new\s+(login|sign[- ]?in)",
        r"sign[- ]?in\s+(alert|attempt|notification)",
        r"used\s+to\s+sign\s+in",
        r"successful\s+(login|sign[- ]?in)",
        r"app[- ]specific\s+password",
        r"password\s+(reset|changed|was\s+changed)",
        r"reset\s+your\s+password",
        r"\bpasskey\b",
        r"recovery\s+(key|code|email)",
        r"two[- ]factor\s+authentication\s+(has\s+been|enabled|disabled|turned)",
        r"\b(receipt|invoice|order|ordered|statement|itinerary|boarding\s+pass|contract|strata|tax|suspicious|unrecognized|unauthorized)\b",
    ]),
    re.IGNORECASE,
)

OTP_MATCH_RE = re.compile(
    "|".join([
        r"\b(verification|login|sign[- ]?in|authentication|auth|2fa|two[- ]factor|access|one[- ]time)\s+(code|passcode|pin)\b",
        r"\bone[- ]time\s+password\b",
        r"\b\d{4,8}\s+is\s+your\b",
        r"\bverify\s+your\s+(email|login|identity)\s+code\b",
        r"\byour\s+(apple(\s+id|\s+account)?|icloud|cloudflare(\s+access)?|porkbun|shop|google|microsoft|github|amazon|openai|anthropic|uber|paypal|steam|discord|tailscale|neon)\s+(verification|login|sign[- ]?in|security|2fa|access)\s+code\b",
    ]),
    re.IGNORECASE,
)


def is_pure_otp_subject(subject):
    s = (subject or "").strip()
    if not s:
        return False
    if OTP_EXCLUDE_RE.search(s):
        return False
    return bool(OTP_MATCH_RE.search(s))


def parse_message_timestamp(internaldate_raw, date_header):
    if internaldate_raw:
        try:
            tt = imaplib.Internaldate2tuple(f'INTERNALDATE "{internaldate_raw}"'.encode("latin1"))
            if tt:
                return time.mktime(tt)
        except Exception:
            pass
    if date_header:
        try:
            return email.utils.parsedate_to_datetime(date_header).timestamp()
        except Exception:
            pass
    return None


def scrub_codes(text):
    return re.sub(r"\b\d{4,8}\b", "[CODE]", text or "")



def load_env():
    env = {}
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS seen_uids (
            uid TEXT PRIMARY KEY,
            seen_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS whitelist (
            sender TEXT PRIMARY KEY,
            added_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS blocklist (
            sender TEXT PRIMARY KEY,
            added_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pending_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT,
            sender TEXT NOT NULL,
            subject TEXT NOT NULL,
            message_id TEXT,
            unsub_url TEXT,
            is_one_click INTEGER NOT NULL DEFAULT 0,
            confidence REAL,
            reason TEXT,
            status TEXT NOT NULL DEFAULT "pending",
            created_at INTEGER NOT NULL,
            auto_unsub_at INTEGER NOT NULL,
            resolved_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS unsub_log (
            sender TEXT PRIMARY KEY,
            unsub_url TEXT,
            last_unsub_at INTEGER NOT NULL,
            http_status INTEGER
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            kind TEXT NOT NULL,
            sender TEXT NOT NULL,
            detail TEXT
        );
        """
    )
    now = int(time.time())
    conn.executemany(
        "INSERT OR IGNORE INTO blocklist(sender, added_at) VALUES (?, ?)",
        [(s.lower().strip(), now) for s in PRESEEDED_BLOCKLIST],
    )
    conn.commit()
    return conn


def is_hard_allowlisted(sender):
    s = (sender or "").strip().lower()
    if not s or "@" not in s:
        return True
    if s in HARD_ALLOW_EMAILS:
        return True
    host = s.rsplit("@", 1)[1]
    if host == "anz.com" or (
        host.endswith(".anz.com")
        and host != "team.anz.com"
        and not host.endswith(".team.anz.com")
    ):
        return True
    for dom in HARD_ALLOW_DOMAINS:
        if host == dom or host.endswith("." + dom):
            return True
    return False


def is_safe_subject(subject):
    return bool(SAFE_SUBJECT_RE.search(subject or ""))


def decode_mime_header(val):
    if not val:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(val))).strip()
    except Exception:
        return str(val).strip()


def extract_sender_email(from_hdr):
    _, addr = email.utils.parseaddr(from_hdr or "")
    return (addr or "").strip().lower()


def clean_snippet(raw_bytes):
    if not raw_bytes:
        return ""
    try:
        txt = raw_bytes.decode("utf-8", errors="replace")
    except Exception:
        txt = str(raw_bytes)
    txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", txt, flags=re.I | re.S)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html.unescape(txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    txt = re.sub(r"\b\d{4,8}\b", "[NUM]", txt)
    return txt[:300]


def parse_one_click_unsubscribe(list_unsub, list_unsub_post):
    if not list_unsub:
        return ("", False)
    urls = re.findall(r"<(https://[^>\s]+)>", list_unsub, flags=re.IGNORECASE)
    url = urls[0].strip() if urls else ""
    is_one_click = bool(
        url
        and list_unsub_post
        and "list-unsubscribe=one-click" in list_unsub_post.lower()
    )
    return (url, is_one_click)


def is_safe_public_https_url(url):
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return False
        infos = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        if not infos:
            return False
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                return False
        return True
    except Exception:
        return False


def fire_rfc8058_unsubscribe(conn, sender, url, is_one_click):
    if not is_one_click or not url:
        return (False, "not_one_click")
    now = int(time.time())
    row = conn.execute(
        "SELECT last_unsub_at FROM unsub_log WHERE sender = ?", (sender,)
    ).fetchone()
    if row and (now - int(row["last_unsub_at"])) < 30 * 86400:
        return (False, "recent_skip")
    if not is_safe_public_https_url(url):
        return (False, "unsafe_url")
    try:
        req = urllib.request.Request(
            url,
            data=b"List-Unsubscribe=One-Click",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "HomelabMailWatcher/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = int(resp.status)
        conn.execute(
            "INSERT OR REPLACE INTO unsub_log(sender, unsub_url, last_unsub_at, http_status) VALUES (?, ?, ?, ?)",
            (sender, url, now, status),
        )
        conn.execute(
            "INSERT INTO events(ts, kind, sender, detail) VALUES (?, ?, ?, ?)",
            (now, "unsubscribed", sender, f"RFC8058 HTTP {status}"),
        )
        conn.commit()
        return (True, f"http_{status}")
    except Exception as e:
        conn.execute(
            "INSERT INTO events(ts, kind, sender, detail) VALUES (?, ?, ?, ?)",
            (now, "unsub_error", sender, str(e)[:120]),
        )
        conn.commit()
        return (False, str(e)[:120])


def imap_connect(env):
    M = imaplib.IMAP4_SSL(env["IMAP_HOST"], int(env.get("IMAP_PORT", "993")), timeout=25)
    M.login(env["IMAP_USER"], env["IMAP_PASS"])
    return M


def imap_ensure_folder(M, folder):
    typ, data = M.list()
    exists = False
    if typ == "OK" and data:
        for line in data:
            if not line:
                continue
            s = line.decode("utf-8", errors="replace")
            if f'"{folder}"' in s or s.rstrip().endswith(" " + folder):
                exists = True
                break
    if not exists:
        M.create(f'"{folder}"')
    return not exists


def imap_move_uid(M, uid_str, dest_folder):
    dest = f'"{dest_folder}"'
    caps = {c.upper() if isinstance(c, str) else c.decode().upper() for c in (M.capabilities or ())}
    if "MOVE" in caps:
        typ, _ = M.uid("MOVE", uid_str, dest)
        if typ == "OK":
            return True
    typ, _ = M.uid("COPY", uid_str, dest)
    if typ != "OK":
        return False
    M.uid("STORE", uid_str, "+FLAGS.SILENT", r"(\Deleted)")
    M.expunge()
    return True


def ha_notify(env, title, message, actions=None, tag=None):
    token = env.get("HA_TOKEN", "")
    ha_url = env.get("HA_URL", "http://127.0.0.1:8123").rstrip("/")
    if not token:
        return False
    data_obj = {"group": "mail-watcher"}
    if tag:
        data_obj["tag"] = tag
    if actions:
        data_obj["actions"] = actions
    payload = json.dumps(
        {
            "title": title,
            "message": message,
            "data": data_obj,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{ha_url}/api/services/notify/mobile_app_ali_alis_iphone",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return 200 <= r.status < 300
    except Exception:
        return False
