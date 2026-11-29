# Backup & Migration Edition

Stable image: `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.5`. [Official stable release](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.5).

Use the [stable Unraid XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.5/templates/my-vfe-docker-unraid-manager.xml). Upload into /boot/config/plugins/dockerMan/templates-user/ and select it in Docker > Add Container. Enter a unique password, verify host mappings and use HTTP port 8230, rsync 8231. Keep the existing /data mapping when upgrading; stop any other edition first. Install matching versions on communicating peers.

Features include local and remote backups, scheduling, retention, checksums, standalone remote transfer and recovery, configuration comparison and editing, and migration with consistent nested bind paths. Original backup server pairing is not required for trusted archive recovery. Remote execution is limited to new standalone containers and unused storage. Compose support is limited to stopped single-service projects and matching data-only local recovery. Nested backup restoration is not yet supported. Keep independent backups and test recovery before relying on it.

HTTP/rsync are not encrypted; use a trusted LAN. Backup archives can contain unmasked secrets. See [stable installation and recovery documentation](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/tree/v0.0.5).

Excluded roadmap: centralized persistent operation history, full multi-container transfer, remote group restore, notifications and hooks.

## Upgrade from an older Manager installation

Finish all operations and resolve recovery-required jobs, back up agent appdata, then change only the Repository tag to `0.0.5` in Unraid Docker Edit and Apply. Keep the existing container name, ports and `/data` mapping. Upgrade communicating peers together. Do not switch the original Migration Edition to this tag unless deliberately installing a different product. Fresh installations use `vfe-docker-unraid-manager` and `/mnt/user/appdata/vfe-docker-unraid-manager`. Existing installations may retain historical names; an optional clean rename requires the [safe verified-copy procedure](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/v0.0.5/INSTALL-UNRAID.md).

## Known limits

Remote migration log deletion and legacy plugin archive import are not implemented. See the [stable release notes](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.5) for the supported recovery scope.


Scheduled remote backups retain local verified archives and retry every 15 minutes while idle, up to 24 automatic retries. Parallel runtime recovery and compact grids are included. No automatic remote retention or selective mount capture yet. Explicit purge overrides local archive protection. Live restore, offline retry, purge and upgrade compatibility have not all been independently verified; see release notes.
