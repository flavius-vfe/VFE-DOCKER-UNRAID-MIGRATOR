# VFE Docker Unraid Migrator 0.0.2

## Highlights
- Transactional destination storage, container and XML backups; source restart fencing and safer recovery.
- Automatic image discovery on source and destination, registry manifest verification and exact local-image reuse.
- Simplified image selection with per-option availability colors and advanced controls.
- Shared storage transfer deduplication, mount preservation and explicit Docker socket approval.
- Improved preflight diagnostics, VFE branding and Unraid Docker icon.
- Bulk failed/finished history deletion and individual completed/rolled-back record deletion.

## Install or upgrade
Image: `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.2`

Download the [stable Unraid XML template](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.2/templates/my-vfe-docker-unraid-migrator.xml). For existing installations, back up agent appdata, preserve existing port and /data mappings, and change the repository tag to 0.0.2 on both servers.

## Important limitations
- Protocol 8: update both agents together, with no active migration or recovery.
- Rollback does not copy new destination writes back to the source.
- Deleting completed history removes its automatic rollback entry point.
- Run on a trusted LAN; Docker socket access is highly privileged.
- Automated tests and scans do not replace live testing on your Unraid hosts.
