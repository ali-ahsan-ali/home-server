# home-server

Sanitized, shareable configuration for my Debian N100 home server and Mac mini status companion.

> **Privacy note:** This repository is intentionally **public** as a reference setup. All secrets, API tokens, OAuth credentials, Cloudflare Tunnel UUIDs, Tailscale tailnet identifiers, personal email allowlists/blocklists, and private family/health services are stripped or replaced with placeholders by a private local sync script before publishing. Live, encrypted, full-fidelity backups (including secrets and SQLite snapshots) run nightly to local Borg + off-site BorgBase.

## Architecture

- **Host:** Intel N100 mini PC running Debian (`192.168.1.100`), Docker Compose stacks, UFW, smartd, nightly Borg/BorgBase backups, and systemd `--user` services.
- **Remote Access:**
  - **Tailscale + TSDProxy** (`*.your-tailnet.ts.net`) for private admin dashboards (`portainer`, `beszel`, `maintainerr`, `bazarr`, `pinchflat`, `jellyfin`, etc.) — guarded by `scripts/tsdproxy-guard.sh` against boot DNS races and false-positive `/healthcheck` responses.
  - **Cloudflare Tunnel (`cloudflared`)** for intentionally exposed services (`homeassistant`, `photos`, `jellyseerr`, static site, etc.). Apps with built-in auth rely on their own login; authless admin tools sit behind Cloudflare Access.
- **DNS:** Self-hosted **AdGuard Home** + dedicated `cloudflared-adguard` tunnel with a Cloudflare Worker failover (`adguard-dns/worker-failover.js`) to Cloudflare for Families DoH if the home origin is unreachable.
- **Monitoring & Alerting:**
  - **Beszel** (CPU, RAM, disk, temps, container metrics)
  - **Homepage** + custom `homelab-status` API (`homepage/status-api.py`) receiving live Tailscale pushes from the Mac mini (`mac-mini/mac-mini-status.mjs`)
  - **autoheal** (restarts unhealthy containers + `ntfy` push)
  - **docker-alerts** (pushes `ntfy` alerts on non-zero container crashes and OOM kills)
  - **Watchtower** (monitor-only weekly digest)
  - **weekly-ops-digest.sh** & **server-doctor** (backup rc, disks, temps, container health, reboot flag, mail-watcher stats)
- **Backups:**
  - `scripts/backup-configs.sh`: nightly Borg + encrypted BorgBase backup of `/opt/docker/.config`, `/opt/tsdproxy`, compose stacks, SQLite `.backup` snapshots (incl. `mail-watcher/state.db`), `adguard-dns`, `mail-watcher`, `foqos-beacon-checker`, `~/.config/systemd/user`, crontabs, and `/etc` configs, with a 1st-of-month restore + SQLite integrity drill.
  - `scripts/backup-immich.sh`: Postgres dump + local 2nd-drive Borg snapshot (+ optional Backblaze B2 via `restic`).

## Layout

| Path | Description |
| --- | --- |
| `adguard-dns/` | AdGuard Home + `cloudflared-adguard` Compose stack (digest-pinned) & DoH failover Worker template |
| `beszel/` | Beszel hub & agent Compose stack |
| `cloudflared/` | Tunnel Compose stack + `config.yml.example` |
| `docker-alerts/` | Lightweight `docker events` crash/OOM `ntfy` alerter |
| `home-assistant/` | Home Assistant Compose stack + nightly `entity-check` verification scripts |
| `homepage/` | Homepage dashboard, custom CSS, YAML config, and `status-api.py` |
| `immich-app/` | Immich server (QuickSync/VAAPI), ML, Valkey, Postgres stack |
| `matter-server/` | Matter.js server + LAN IPv6/Thread route script for HomePod border routers |
| `media-server/` | Jellyfin, Jellyseerr, Sonarr, Radarr, Prowlarr, Bazarr, Maintainerr, qBittorrent, Watchtower, autoheal (digest-pinned) |
| `personal-site/` | Static nginx site Compose stack & `nginx.conf` |
| `pinchflat/` | YouTube highlights archiver (digest-pinned) |
| `portainer/` | Portainer CE (Tailscale-only; scratch image has no internal shell healthcheck) |
| `tsdproxy/` | TSDProxy Compose stack + `tsdproxy.yaml.example` |
| `scripts/` | `backup-configs.sh`, `backup-immich.sh`, `qbit-orphan-cleanup.py`, `server-doctor`, `server-update`, `tsdproxy-guard.sh`, `weekly-ops-digest.sh`, `tcp_relay.py` |
| `services/mail-watcher/` | IMAP spam/marketing filter + 1-hour expired OTP auto-cleaner + HA actionable listener (sanitized lists + `.env.example`) |
| `services/foqos-beacon-checker/` | M5Stack BLE zone beacon alive checker |
| `systemd-user/` | Sanitized user systemd unit templates |
| `mac-mini/` | macOS LaunchAgent & Tailscale status pusher (`mac-mini-status.mjs`) |

## Using These Configs

1. Copy `.env.example` / `*.example` files to their real filenames and fill in your own secrets and IDs.
2. Replace placeholders:
   - `YOUR-TUNNEL-UUID`
   - `your-tailnet.ts.net`
   - `example.com` / `example.org`
   - `YOUR_SERVER_TAILSCALE_IP` / `YOUR_MAC_TAILSCALE_IP` / `YOUR_MAC_LAN_IP` / `your-mac.local`
   - `YOUR-SECRET-PATH` (in `adguard-dns/worker-failover.js`)
   - `00000000-0000-0000-0000-000000000000` (Foqos beacon UUID)
   - `YOUR_TS_OAUTH_CLIENT_ID` / `YOUR_TS_OAUTH_CLIENT_SECRET` (in `tsdproxy/tsdproxy.yaml.example`)
3. Never commit live `.env`, `credentials.json`, `tsdproxy.yaml`, `AdGuardHome.yaml`, or runtime databases.

## Re-syncing from Live Hosts

Run your private local `sync-home-server-public.sh` script against this clone, review `git diff` and the leak scan output, then commit and push.
