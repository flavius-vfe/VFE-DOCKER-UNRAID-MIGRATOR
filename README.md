# VFE Docker Backup & Migration Manager — 0.0.5

Stable release source. Independent from Migration Edition 0.0.2. [Official homepage](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR).

Image: `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.5` (after release publication). [Installation and upgrade](INSTALL-UNRAID.md) · [Configuration](CONFIGURATION.md) · [Recovery](RECOVERY.md) · [Security](SECURITY.md) · [Release notes](RELEASE-MANAGER.md).

| Setting | Stable Manager |
|---|---|
| Container | vfe-docker-unraid-manager |
| Appdata | /mnt/user/appdata/vfe-docker-unraid-manager |
| HTTP WebUI | 8230 |
| rsync | 8231 |

### Backup failure isolation and history logs

Verified archives are published independently of original runtime recovery. Individual archive failures are recorded and the remaining safely stopped members continue. A failed stop skips related shared-storage/VPN components; preflight remains strict. Partial groups cannot be group-restored; incomplete VPN groups are not replicated remotely. Retention is skipped on partial/recovery failures. Recovery-required still blocks new operations. Failed partial files remain hidden for diagnosis. Log refresh preserves scroll position and expanded state, with optional follow and copy (manual selection on HTTP). Up to 5,000 recent events are retained.

Backup operation results appear beneath each operation log: successful verified/published containers and failed or unpublished containers with reasons. Runtime recovery warnings and remote-copy failures are separate from local archive results. Older records without explicit per-container results show only confirmed publications and identify missing publications without guessing their cause.

### Failed backup storage and deletion

Manual and scheduled captures (including local capture for remote backup) retain failed members under `<root>/<server>/_failed_backups/<uuid>/FAILED.json`, with available incomplete files in `incomplete/`. Failure before capture creates a metadata-only record. These are excluded from the normal restore catalog. Backup History has a separate failed list and a confirmed per-record deletion action. Deletion requires local job ownership, no active operations or unresolved restore/migration recovery, and rejects verified unpublished archives. Failure-only records may be deleted during backup recovery. Unknown interrupted staging and remote receiver staging remain protected for manual review. Failed restore operations show a separate result summary; valid source backups and rollback data are not deleted. Group restores remain transactional. Remote transfer errors remain operation warnings rather than marking valid local archives failed.

### Server-name-only backup directories

New local backups, remote backup receivers, and existing archive transfers use the exact configured filesystem-safe server name (for example `Tower3`). No automatic identity suffix is created. The hidden `.vfe-server.json` ownership marker remains necessary. If the canonical folder belongs to a different identity or contains unowned data, the operation stops before writing archives rather than mixing data. Legacy suffixed directories remain discoverable and are never renamed, merged or deleted automatically. Development agents have independent identities; never share their state or backup root with stable agents. Resolve existing ownership conflicts using verified copies and identity review before attempting consolidation.

### Scheduled remote backups

Choose a paired destination and separate local/remote paths in New backup schedule, and confirm trusted LAN transfer. Schedules are created disabled. Local capture proceeds when the remote is offline or busy, and verified local archives are protected from deletion/retention until remote publication is confirmed. The scheduler retries pending remote copies every 15 minutes when idle, up to 24 automatic retries per backup (in addition to the initial transfer attempt), without stopping workloads again; an uncertain response is reconciled against the receiver journal before retry. Incomplete VPN dependency groups remain local-only. Previous remote partial staging remains protected; no automatic remote retention or deletion is introduced. Local retention remains the existing single-container policy, and is skipped when a remote copy is pending. Update both peers to the same stable version. Deleting a schedule does not delete archives or cancel previously queued remote copies.

Retry counts are persisted before each attempt and survive restarts. After 24 unsuccessful automatic retries, the job stops retrying and retains the actual remote failure or unconfirmed status. Local verified archives remain protected. The six-hour nominal retry window excludes transfer duration and busy-agent delays. A subsequent scheduled backup has its own retry budget.


### Recovery and compact interface

Independent runtime groups recover concurrently, with per-container health countdowns. Running but unhealthy workloads can produce a warning rather than a recovery lock when original runtime and restart policies are restored. Genuine unresolved runtime failures remain protected. Discover Backups, Create Backup and Schedules use responsive compact grids.

### Destructive purge

The explicit typed confirmation `PURGE /mnt/user/backups/docker` permanently removes all contents of that local root, including pinned and protected archives, clears visible backup/restore logs and cancels affected pending local remote retries. Internal runtime journals, agent state, schedules and remote server storage are retained. Active operations and unresolved restore/migration recovery block purge. Make independent copies first.

See release notes for live validation limits.
