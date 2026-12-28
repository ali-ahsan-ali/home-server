#!/usr/bin/env python3
"""
Always-on LAN heartbeat checker for the Foqos Bluetooth Zone beacon.

Probes the ESPHome ATOM Matrix beacon over local Wi-Fi (IPv4 TCP to OTA port
3232) on a background loop every 5 s, and serves GET /beacon/alive?uuid=...
instantly from the cached snapshot.

Fail-closed:
- If the beacon loses power/Wi-Fi for > 15 s, returns alive: false (well
  before Foqos's 30 s BLE disconnect grace finishes).
- If the requested UUID does not match, returns alive: false.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("FOQOS_BEACON_PORT", "18765"))
BEACON_HOST = os.environ.get("FOQOS_BEACON_WIFI_HOST", "foqos-beacon.local").strip()
BEACON_PORT = int(os.environ.get("FOQOS_BEACON_WIFI_PORT", "3232"))
BEACON_UUID = os.environ.get(
    "FOQOS_BEACON_UUID", "00000000-0000-0000-0000-000000000000"
).upper()
PROBE_INTERVAL = float(os.environ.get("FOQOS_BEACON_PROBE_INTERVAL", "5.0"))
PROBE_TIMEOUT = float(os.environ.get("FOQOS_BEACON_PROBE_TIMEOUT", "2.0"))
STALE_SECONDS = float(os.environ.get("FOQOS_BEACON_STALE_SECONDS", "15.0"))

_state_lock = threading.Lock()
_last_seen_monotonic = None
_last_ip = None
_last_status = "starting"


def _probe_once():
    try:
        infos = socket.getaddrinfo(
            BEACON_HOST, BEACON_PORT, socket.AF_INET, socket.SOCK_STREAM
        )
    except OSError as exc:
        return False, None, f"resolve_failed({exc})"

    last_err = "connect_failed"
    for family, socktype, proto, _, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(PROBE_TIMEOUT)
        try:
            sock.connect(sockaddr)
            return True, sockaddr[0], "connected"
        except OSError as exc:
            last_err = f"connect_failed({exc})"
        finally:
            try:
                sock.close()
            except OSError:
                pass
    return False, None, last_err


def _probe_loop():
    global _last_seen_monotonic, _last_ip, _last_status
    while True:
        ok, ip, status = _probe_once()
        now = time.monotonic()
        with _state_lock:
            prev_status = _last_status
            if ok:
                _last_seen_monotonic = now
                _last_ip = ip
            _last_status = status
        if status != prev_status:
            print(
                f"Wi-Fi probe {BEACON_HOST}:{BEACON_PORT} -> {status}"
                + (f" ({ip})" if ip else ""),
                flush=True,
            )
        time.sleep(PROBE_INTERVAL)


def build_payload(requested_uuid):
    now = time.monotonic()
    with _state_lock:
        seen_at = _last_seen_monotonic
        ip = _last_ip
        status = _last_status

    age = (now - seen_at) if seen_at is not None else None
    wifi_alive = age is not None and age <= STALE_SECONDS

    uuid_matches = (
        not requested_uuid or requested_uuid.strip().upper() == BEACON_UUID
    )

    if not uuid_matches:
        alive = False
        method = "none"
        reason = "uuid_mismatch"
    elif wifi_alive:
        alive = True
        method = "wifi"
        reason = "wifi_alive"
    else:
        alive = False
        method = "none"
        reason = "wifi_unreachable"

    payload = {
        "alive": alive,
        "reason": reason,
        "method": method,
        "wifi_alive": wifi_alive,
        "wifi_status": status,
        "wifi_host": BEACON_HOST,
        "uuid": BEACON_UUID,
        "timestamp": int(time.time()),
    }
    if ip:
        payload["wifi_ip"] = ip
    if age is not None:
        payload["wifi_seen_seconds_ago"] = round(age, 1)
    return payload


class DualStackHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class BeaconHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/beacon/alive", "/health"):
            self._send_json(404, {"error": "not_found"})
            return

        query = parse_qs(parsed.query)
        requested_uuid = query.get("uuid", [None])[0]
        self._send_json(200, build_payload(requested_uuid))

    def _send_json(self, status_code, payload):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def main():
    thread = threading.Thread(target=_probe_loop, daemon=True)
    thread.start()
    server = DualStackHTTPServer(("::", PORT), BeaconHandler)
    print(
        f"foqos-beacon-checker listening on [::]:{PORT} "
        f"(host={BEACON_HOST}:{BEACON_PORT}, uuid={BEACON_UUID}, stale={STALE_SECONDS}s)",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
