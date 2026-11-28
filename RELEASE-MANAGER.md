# Backup & Migration Edition 0.0.3 — Stable

Independent stable edition; does not replace Migration Edition 0.0.2. Image: `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.3`.

Includes migration, local and remote backups, scheduling, retention, verified archives, unified restore configuration and standalone remote recovery. Matching nested bind paths supported for migration. HTTP/rsync on trusted LAN, no HTTPS requirement. Keep existing manager container name, ports 8230/8231 and appdata when upgrading. Stop other edition before operations; pair matching versions only.

Known limits: nested backup restore blocked; Compose limited to stopped single-service data-only recovery; remote restore limited to new standalone containers with unused storage; legacy plugin import not implemented. Remote log deletion not implemented. Maintain independent backups; do not expose LAN services publicly.
