#!/usr/bin/env bash
# Nightly at 21:07 from ali's crontab on the server (added 9 Nov): checks that every entity
# the installed Home Assistant packages name still exists, because on 9 Nov a renamed
# bathroom door sensor silently stopped bathroom cleans and shower detection. A missing
# entity, or a check that cannot run (Home Assistant down, token rejected), is pushed to
# the ntfy topic the other server alerts use; a pass says nothing.
# Every run is appended to entity-check.log beside this script.
# Tests may set HA_TOKEN and NOTIFY_WEBHOOK_URL and pass arguments on to the check.
set -uo pipefail
here=$(dirname "$(readlink -f "$0")")
: "${HA_TOKEN:=$(grep -E '^HA_TOKEN=' /home/user/server/home-assistant/.env | cut -d= -f2-)}"
: "${NOTIFY_WEBHOOK_URL:=$(grep -E '^NOTIFY_WEBHOOK_URL=' /home/user/server/media-server/.env | cut -d= -f2-)}"
export HA_TOKEN
output=$(timeout 300 docker exec -i -e HA_TOKEN homeassistant python - --server "$@" \
  < "$here/test_entities_exist.py" 2>&1)
status=$?
printf '=== %s exit %s\n%s\n' "$(date -Is)" "$status" "$output" >> "$here/entity-check.log"
[ "$status" -eq 0 ] && exit 0

if grep -q '^MISSING' <<< "$output"; then
  title="Home Assistant: a device was renamed or removed"
  body="These are named in the Home Assistant packages but no longer exist, so automations using them won't work:
$(grep '^MISSING' <<< "$output" | sed 's/^MISSING /- /' | head -8)"
else
  title="Home Assistant entity check couldn't run"
  reason=$(tail -n 1 <<< "$output")
  [ "$status" -eq 124 ] && reason="It didn't finish within 5 minutes."
  body="${reason:-Exit status $status.}
Log: $here/entity-check.log"
fi
curl -fsS -m 30 -H "Title: $title" -H "Tags: warning" -d "$body" "$NOTIFY_WEBHOOK_URL" > /dev/null \
  || echo "ntfy post failed" >> "$here/entity-check.log"
exit "$status"
