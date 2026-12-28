import http.client
import http.server
import json
import os
import socket
import threading
import time
import urllib.request
from datetime import datetime, timezone, timedelta

SYDNEY = timezone(timedelta(hours=11))
PUSH_TOKEN = open("/app/mac-status.token").read().strip() if os.path.exists("/app/mac-status.token") else ""
MAC_STATE = {"ts": 0.0, "data": None}
MAC_LOCK = threading.Lock()
MAC_STALE_SECONDS = 60.0

def check_http(url, timeout=1.5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status < 500
    except Exception:
        return False

def check_tcp(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False

def file_mtime_str(path):
    try:
        ts = os.path.getmtime(path)
        dt = datetime.fromtimestamp(ts, tz=SYDNEY)
        return dt.strftime("%d %b %H:%M")
    except Exception:
        return "Unknown"

def get_mac_status():
    with MAC_LOCK:
        age = time.time() - MAC_STATE["ts"]
        if MAC_STATE["data"] and age <= MAC_STALE_SECONDS:
            return MAC_STATE["data"], 200
    return {
        "ok": False,
        "host": "Mac mini M2 (16GB)",
        "diskFree": "Offline",
        "diskUsedPct": "-",
        "ramFree": "-",
        "uptime": "Offline",
        "agents": {"antigravity": "Offline", "claudeRc": "Offline"},
        "services": {"transport": "Offline", "launchAgents": "Offline"},
    }, 200

def is_mac_online():
    with MAC_LOCK:
        return bool(MAC_STATE["data"] and (time.time() - MAC_STATE["ts"]) <= MAC_STALE_SECONDS)

def get_debian_ops():
    cf_ok = check_http("http://127.0.0.1:2000/ready")
    tsd_ok = check_tcp("127.0.0.1", 8080)
    matter_ok = check_tcp("127.0.0.1", 5580)
    return {
        "cloudflared": "Healthy" if cf_ok else "Down",
        "tsdproxy": "Running" if tsd_ok else "Down",
        "matter": "Running" if matter_ok else "Down",
        "healthSyncLast": file_mtime_str("/host_logs/health_sync.log"),
        "immichBackupLast": file_mtime_str("/host_logs/immich_backup.log"),
        "qbitCleanupLast": file_mtime_str("/host_logs/qbit_cleanup.log"),
    }

class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path, timeout=2.0):
        super().__init__("localhost", timeout=timeout)
        self.sock_path = sock_path
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.sock_path)

def get_docker_summary():
    try:
        conn = UnixHTTPConnection("/var/run/docker.sock", timeout=2.0)
        conn.request("GET", "/containers/json?all=1")
        resp = conn.getresponse()
        containers = json.loads(resp.read().decode("utf-8"))
        conn.close()
        total = len(containers)
        running = sum(1 for c in containers if c.get("State") == "running")
        unhealthy = []
        stopped = []
        for c in containers:
            name = (c.get("Names") or ["unknown"])[0].lstrip("/")
            status = (c.get("Status") or "").lower()
            if c.get("State") != "running":
                stopped.append(name)
            elif "unhealthy" in status:
                unhealthy.append(name)
        return {
            "running": str(running),
            "unhealthy": len(unhealthy),
            "stopped": len(stopped),
            "status": "All Healthy" if not unhealthy else ", ".join(unhealthy[:3]),
        }, 200
    except Exception as e:
        return {"running": "Error", "unhealthy": "-", "stopped": "-", "status": str(e)[:40]}, 200

class InternalHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def send_json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.path == "/health":
            self.send_json(200, {"status": "ok"})
        elif self.path == "/mac":
            data, code = get_mac_status()
            self.send_json(code, data)
        elif self.path == "/mac/health":
            ok = is_mac_online()
            self.send_json(200 if ok else 503, {"status": "ok" if ok else "offline"})
        elif self.path == "/debian-ops":
            self.send_json(200, get_debian_ops())
        elif self.path == "/docker":
            data, code = get_docker_summary()
            self.send_json(code, data)
        else:
            self.send_json(404, {"error": "not found"})

class PushHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_POST(self):
        if self.path != "/mac-push":
            self.send_response(404)
            self.end_headers()
            return
        auth = self.headers.get("Authorization", "")
        if not PUSH_TOKEN or auth != f"Bearer {PUSH_TOKEN}":
            self.send_response(403)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 16384:
            self.send_response(400)
            self.end_headers()
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self.send_response(400)
            self.end_headers()
            return
        with MAC_LOCK:
            MAC_STATE["ts"] = time.time()
            MAC_STATE["data"] = data
        self.send_response(204)
        self.end_headers()

if __name__ == "__main__":
    ts_server = http.server.ThreadingHTTPServer(("YOUR_SERVER_TAILSCALE_IP", 11437), PushHandler)
    threading.Thread(target=ts_server.serve_forever, daemon=True).start()
    http.server.ThreadingHTTPServer(("172.17.0.1", 11436), InternalHandler).serve_forever()
