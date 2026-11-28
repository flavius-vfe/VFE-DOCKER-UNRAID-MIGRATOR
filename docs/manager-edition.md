# Backup & Migration Edition

Current testing image: `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.3-beta.1`. Independent stable edition: 0.0.3. Stable publication must complete before using tag `0.0.3`; see the [release workflow](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/actions/runs/46197727150).

Use the [current XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/development/v0.0.3/templates/my-vfe-docker-unraid-migrator-v003-beta.xml). Upload into /boot/config/plugins/dockerMan/templates-user/ and select it in Docker > Add Container. Enter a unique password, verify host mappings and use HTTP port 8230, rsync 8231. Keep the existing /data mapping when upgrading; stop any other edition first. Install matching versions on communicating peers.

Features include local and remote backups, scheduling, retention, checksums, standalone remote transfer and recovery, configuration comparison and editing, and migration with consistent nested bind paths. Original backup server pairing is not required for trusted archive recovery. Remote execution is limited to new standalone containers and unused storage. Compose support is limited to stopped single-service projects and matching data-only local recovery. Nested backup restoration is not yet supported. Keep independent backups and test recovery before relying on it.

HTTP/rsync are not encrypted; use a trusted LAN. Backup archives can contain unmasked secrets. See [development documentation](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/development/v0.0.3/README.md).

Excluded roadmap: centralized persistent operation history, full multi-container transfer, remote group restore, notifications and hooks.
