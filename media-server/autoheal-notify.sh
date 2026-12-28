#!/bin/sh
# autoheal POST_RESTART_SCRIPT: called as  <name> <short-id> <state> <timeout>
# Sends one ntfy push with a readable title instead of autoheal's raw JSON webhook.
[ -n "$NOTIFY_WEBHOOK_URL" ] || exit 0
name="${1:-unknown}"
state="${3:-unhealthy}"
curl -fsS -m 15 \
  -H "Title: autoheal restarted ${name}" \
  -H "Priority: high" \
  -H "Tags: warning" \
  -d "Container ${name} (${2:-?}) was ${state} and was restarted by autoheal on 192.168.1.100." \
  "$NOTIFY_WEBHOOK_URL" >/dev/null 2>&1 || true
