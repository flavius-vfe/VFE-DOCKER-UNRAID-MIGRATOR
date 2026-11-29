# VFE Docker Backup & Migration Manager — development 0.0.6-beta.1

Development and debugging branch based on the released Manager v0.0.5. Not a stable release. Public stable editions remain Migration 0.0.2 and Manager 0.0.5: [official homepage](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR).

Development image: `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.6-beta.1` (available after successful CI publication). [Unraid development XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/heads/development/v0.0.6/templates/my-vfe-docker-unraid-manager-dev.xml) · [Install and testing guide](INSTALL-UNRAID.md) · [Configuration](CONFIGURATION.md) · [Recovery](RECOVERY.md) · [Security](SECURITY.md).

| Setting | Development |
|---|---|
| Container | vfe-docker-unraid-manager-dev |
| Appdata | /mnt/user/appdata/vfe-docker-unraid-manager-dev |
| HTTP WebUI | 8240 |
| rsync | 8241 |

The development tag is intentionally movable during testing. Every push runs regression and local rsync tests plus vulnerability and secret scans before publishing only the development tag. Stable releases and stable tags are never published from this branch. Promotion requires explicit approval and a separately prepared release branch/version.

Use disposable workloads, fresh agent identity and separate test backup roots. Never mount production agent appdata into the development instance. Stop other editions on participating hosts before operations; separate ports and appdata do not isolate Docker or host storage. Keep HTTP/rsync on trusted LAN only. Install matching development builds on peers. Existing recovery limitations remain unchanged.

New development baseline: stable Manager 0.0.5 functionality retained. Selective storage mappings and monitor coordination are future work.

### Backup failure isolation and history logs

Verified archives are published independently of original runtime recovery. Individual archive failures are recorded and the remaining safely stopped members continue. A failed stop skips related shared-storage/VPN components; preflight remains strict. Partial groups cannot be group-restored; incomplete VPN groups are not replicated remotely. Retention is skipped on partial/recovery failures. Recovery-required still blocks new operations. Failed partial files remain hidden for diagnosis. Log refresh preserves scroll position and expanded state, with optional follow and copy (manual selection on HTTP). Up to 5,000 recent events are retained.

Backup operation results appear beneath each operation log: successful verified/published containers and failed or unpublished containers with reasons. Runtime recovery warnings and remote-copy failures are separate from local archive results. Older records without explicit per-container results show only confirmed publications and identify missing publications without guessing their cause.

### Failed backup storage and deletion

Manual and scheduled captures (including local capture for remote backup) retain failed members under `<root>/<server>/_failed_backups/<uuid>/FAILED.json`, with available incomplete files in `incomplete/`. Failure before capture creates a metadata-only record. These are excluded from the normal restore catalog. Backup History has a separate failed list and a confirmed per-record deletion action. Deletion requires terminal local job ownership, no active/recovery-required operations, no links or nested mounts, and rejects verified unpublished archives. Unknown interrupted staging and remote receiver staging remain protected for manual review. Failed restore operations show a separate result summary; valid source backups and rollback data are not deleted. Group restores remain transactional. Remote transfer errors remain operation warnings rather than marking valid local archives failed.

### Server-name-only backup directories

New local backups, remote backup receivers, and existing archive transfers use the exact configured filesystem-safe server name (for example `Tower3`). No automatic identity suffix is created. The hidden `.vfe-server.json` ownership marker remains necessary. If the canonical folder belongs to a different identity or contains unowned data, the operation stops before writing archives rather than mixing data. Legacy suffixed directories remain discoverable and are never renamed, merged or deleted automatically. Development agents have independent identities; use a separate test backup root from stable agents. Resolve existing ownership conflicts using verified copies and identity review before attempting consolidation.

### Scheduled remote backups

Choose a paired destination and separate local/remote paths in New backup schedule, and confirm trusted LAN transfer. Schedules are created disabled. Local capture proceeds when the remote is offline or busy, and verified local archives are protected from deletion/retention until remote publication is confirmed. The scheduler retries pending remote copies every 15 minutes when idle, up to 24 automatic retries per backup (in addition to the initial transfer attempt), without stopping workloads again; an uncertain response is reconciled against the receiver journal before retry. Incomplete VPN dependency groups remain local-only. Previous remote partial staging remains protected; no automatic remote retention or deletion is introduced. Local retention remains the existing single-container policy, and is skipped when a remote copy is pending. Update both peers to the same development build. Deleting a schedule does not delete archives or cancel previously queued remote copies.

Retry counts are persisted before each attempt and survive restarts. After 24 unsuccessful automatic retries, the job stops retrying and retains the actual remote failure or unconfirmed status. Local verified archives remain protected. The six-hour nominal retry window excludes transfer duration and busy-agent delays. A subsequent scheduled backup has its own retry budget.
