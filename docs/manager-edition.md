# Backup & Migration Edition

Stable image: `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.3`. [Official stable release](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.3).

Use the [stable Unraid XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.3/templates/my-vfe-docker-unraid-migrator-v003-beta.xml). Upload into /boot/config/plugins/dockerMan/templates-user/ and select it in Docker > Add Container. Enter a unique password, verify host mappings and use HTTP port 8230, rsync 8231. Keep the existing /data mapping when upgrading; stop any other edition first. Install matching versions on communicating peers.

Features include local and remote backups, scheduling, retention, checksums, standalone remote transfer and recovery, configuration comparison and editing, and migration with consistent nested bind paths. Original backup server pairing is not required for trusted archive recovery. Remote execution is limited to new standalone containers and unused storage. Compose support is limited to stopped single-service projects and matching data-only local recovery. Nested backup restoration is not yet supported. Keep independent backups and test recovery before relying on it.

HTTP/rsync are not encrypted; use a trusted LAN. Backup archives can contain unmasked secrets. See [development documentation](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/development/v0.0.3/README.md).

Excluded roadmap: centralized persistent operation history, full multi-container transfer, remote group restore, notifications and hooks.

## Upgrade from 0.0.3-beta.1

Finish all operations and resolve recovery-required jobs, back up agent appdata, then change only the Repository tag to `0.0.3` in Unraid Docker Edit and Apply. Keep the existing container name, ports and `/data` mapping. Upgrade communicating peers together. Do not switch the original Migration Edition to this tag unless deliberately installing a different product. The historical `-beta` suffix in the Manager name and appdata is retained for compatibility.

## Known limits

Remote migration log deletion and legacy plugin archive import are not implemented. See the [stable release notes](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.3) for the supported recovery scope.

## Clean Manager naming (0.0.4 maintenance release)

The next stable Manager release uses `vfe-docker-unraid-manager` as its container name, `/mnt/user/appdata/vfe-docker-unraid-manager` as its default appdata, and `my-vfe-docker-unraid-manager.xml` as its template. Ports remain 8230/8231. [Check publication status](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/actions/runs/46198779048) before installing 0.0.4. The current published 0.0.3 template and image remain unchanged.

Existing users can keep their existing appdata and name when upgrading. For a clean rename, follow the [verified-copy upgrade procedure](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/release/backup-manager/INSTALL-UNRAID.md); never delete the old directory or run both copies of the same server identity.

