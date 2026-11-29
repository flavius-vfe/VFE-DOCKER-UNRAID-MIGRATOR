# Migration safety and recovery — Manager Edition

## Before starting

Both agents must use matching releases and protocol 8. Make an independent backup of critical data. Disable Unraid Docker autostart for the source and any destination container being replaced; the agent manages Docker restart policy but cannot control Unraid's separate autostart configuration. Stop unrelated writers and do not change Docker containers, storage mounts or paths during a job. Keep sufficient free space on the destination agent's /data filesystem for a full copy of every existing destination bind path or named volume being modified, plus temporary archives.

## Transaction lifecycle

1. The source reserves the destination; both agents reject overlapping migration jobs.
2. The destination image is pulled, selected or transferred before source shutdown.
3. The destination records its journal at /data/transactions/<job-id>/journal.json. Existing destination containers are stopped, their Docker restart policy is disabled, and they are renamed vfe-backup-<job-id>. Existing bind data and volume contents are copied with rsync preserving metadata; existing destination XML is saved. No destination storage writes are permitted until backups complete.
4. Initial sync is followed by source shutdown (including Docker restart-policy fencing), final sync, destination creation, health stabilization and an explicit commit.
5. On a confirmed pre-commit failure, the destination stops/removes the job-labeled container, restores original storage and template data, removes job-owned newly created volumes, and restores the replaced destination container's name, restart policy and running state. The source can restart only after a successful cleanup response.

Named volumes are preserved rather than deleted and recreated during replacement. Nonstandard destination volume drivers/options, overlapping paths, shared destination storage, and symlinked or nested-mount targets are rejected. A stopped backup container can still reserve a static network identity; if recreation conflicts, the job fails safely. Automatically created Docker networks and pre-staged images may remain after failure; inspect them before removing them.

## Recovery required

A job may show recovery_required if a connection drops during commit or cleanup, a destination restore fails, or an agent restarts at an ambiguous point. This deliberately blocks new migrations.

- Do not start the source, remove the journal, delete backup data or delete a retained container while the destination state is unknown.
- Identify the job ID in the source job history. On the destination inspect /data/transactions/<job-id>/journal.json and the Docker containers labeled com.unraid.migrator.job_id=<job-id>. Verify the source is stopped and inspect the destination running/health state. Journal state committed means the destination owns the cutover; do not automatically restore stale source data.
- For an uncommitted transaction, retry the authenticated recovery operation when available, or follow the journal with an experienced administrator. Restore storage from the numbered storage-* snapshots only with both competing containers stopped. Restore the saved template and rename/re-enable the previous destination definition only after data restoration. If cleanup cannot be verified, keep both migration instances stopped and retain all snapshots.
- If manual reconciliation is needed, back up the agent appdata first. The source jobs/<job-id>.json and destination journal are evidence of the transaction; do not edit their status until an administrator has verified all storage, containers and ownership. Do not treat deleting a journal as recovery.

## After successful migration

The destination is authoritative. The original source remains stopped with Docker restart policy disabled unless explicitly removed. Retained destination backup containers and snapshots occupy space. Once the new service and independent backup are verified, remove only the specific stopped backup container and numbered snapshot payloads for that job. Preserve journal.json as an idempotency record; do not remove active/recovery journals. Never start a retained backup container against the migrated storage.

The existing Roll back button stops and fences the migrated container before restarting the original source. It does **not** synchronize writes made after cutover or restore pre-existing destination data after a successful commit. Use a planned reverse migration or independent backup/restore if those writes must be preserved. Old protocol-6 jobs cannot use protocol-7 transactional rollback.

## Test before production

Validate on disposable containers across two Unraid hosts. Test a failed image pull, full destination backup filesystem, rsync disconnect, unhealthy destination, concurrent requests, peer loss during create/commit, process interruption, file mounts, named volumes and manual rollback. Verify both Docker and Unraid autostart behavior after host reboot. The built-in health check is Docker-based, not an application-specific end-to-end probe.

For renaming or upgrading the agent itself, see [installation and naming transition](INSTALL-UNRAID.md). Do not rename agent appdata while jobs or recovery records are active.

Resolve active or recovery-required jobs before switching builds. Retain the pre-upgrade stable state and independent backups. Never start stable against development appdata.


## Limitations
Local retention is limited to eligible single-container backups. No automatic remote retention. Existing identity conflicts are blocked rather than automatically adopted. Nested backup restoration, full remote group restore and selective mapping backup are not introduced here. Monitoring/watchdog tools must not restart workloads during capture. Purge permanently deletes even protected local archives and cancels affected pending retries; runtime recovery records are retained. Trusted LAN only.

Live local and remote capture were demonstrated during development; live restore, offline retry, purge and in-place upgrade have not all been independently verified. Validate on disposable workloads before relying on production recovery.