#!/usr/bin/env bash
# Runs on the server: checks nightly-entity-check.sh against the live Home Assistant with
# a local stand-in for ntfy, so nothing reaches the phone. Uses copies of the scripts in a
# temporary folder, so the real entity-check.log is untouched.
# Run from the Mac: ssh 192.168.1.100 'bash /home/user/server/home-assistant/entity-check/test_nightly_entity_check.sh'
set -uo pipefail
installed=$(dirname "$(readlink -f "$0")")
work=$(mktemp -d)
trap 'kill "$listener" 2>/dev/null; rm -rf "$work"; docker exec homeassistant rm -rf /tmp/entity-check-test' EXIT
cp "$installed/nightly-entity-check.sh" "$installed/test_entities_exist.py" "$work/"

python3 - "$work" <<'PY' &
import http.server, json, pathlib, sys
work = pathlib.Path(sys.argv[1])
class Capture(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length'])).decode()
        with (work / 'posts').open('a') as f:
            f.write(json.dumps({'title': self.headers['Title'], 'body': body}) + '\n')
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass
server = http.server.HTTPServer(('127.0.0.1', 0), Capture)
(work / 'port').write_text(str(server.server_port))
server.serve_forever()
PY
listener=$!
for _ in $(seq 50); do [ -s "$work/port" ] && break; sleep 0.1; done
export NOTIFY_WEBHOOK_URL="http://127.0.0.1:$(cat "$work/port")/"
fail() { echo "FAIL $*"; cat "$work/posts" 2>/dev/null; exit 1; }
posts() { [ -f "$work/posts" ] && wc -l < "$work/posts" || echo 0; }

"$work/nightly-entity-check.sh"; status=$?
[ "$status" -eq 0 ] || fail "the installed packages should pass (exit $status): $(tail -n 3 "$work/entity-check.log")"
[ "$(posts)" -eq 0 ] || fail "a pass must not alert"
grep -q ' exit 0$' "$work/entity-check.log" || fail "a pass must be logged"
echo "PASS the nightly entity check is silent when every entity exists, and logs the run"

docker exec homeassistant sh -c 'rm -rf /tmp/entity-check-test && mkdir /tmp/entity-check-test &&
  cp /config/packages/bedroom_simple.yaml /config/packages/house.yaml /config/packages/vacuum.yaml /tmp/entity-check-test/ &&
  echo "      entity_id: binary_sensor.renamed_for_test" >> /tmp/entity-check-test/vacuum.yaml'
"$work/nightly-entity-check.sh" --packages /tmp/entity-check-test; status=$?
[ "$status" -ne 0 ] || fail "a missing entity must fail the check"
[ "$(posts)" -eq 1 ] || fail "a missing entity must alert once"
grep -q '"title": "Home Assistant: a device was renamed or removed"' "$work/posts" || fail "wrong title"
grep -q 'binary_sensor.renamed_for_test  (vacuum.yaml:' "$work/posts" || fail "the alert must name the entity and where"
echo "PASS a renamed entity alerts the ntfy topic with its name and package line"

rm -f "$work/posts"
HA_TOKEN=not-a-token "$work/nightly-entity-check.sh"; status=$?
[ "$status" -ne 0 ] || fail "a rejected token must fail the check"
[ "$(posts)" -eq 1 ] || fail "a check that cannot run must alert once"
grep -q '"title": "Home Assistant entity check couldn'"'"'t run"' "$work/posts" || fail "wrong title"
echo "PASS a check that cannot run alerts instead of staying silent"

crontab -l | grep -qxF "7 21 * * * $installed/nightly-entity-check.sh" \
  || fail "ali's crontab must run $installed/nightly-entity-check.sh at 21:07"
echo "PASS the check is scheduled every night at 21:07"
