# VFE Docker Backup & Migration Manager 0.0.5

Promoted from the compact UI development checkpoint `cebdf01a8398bbc18e687b201ec198acd39ef8e9`.

- Scheduled remote backups retain verified local copies when the destination is unavailable. Retry existing archives every 15 minutes while idle, up to 24 automatic retries, with receiver-journal reconciliation.
- Independent backup failure reporting, protected incomplete groups, server-name-only folders, and separate verified/published counters.
- Parallel independent runtime recovery (up to four groups), health countdown, and completed-with-warnings reporting.
- Individual failed-record deletion and explicitly confirmed destructive local purge at /mnt/user/backups/docker.
- Compact responsive four-column discovery, manual backup and schedules interfaces; operations remain at the top of history.

## Upgrade
Finish jobs and resolve recovery first. Save agent appdata and independent workload backups. Change the stable Manager repository tag from 0.0.4 to 0.0.5, retaining the existing name, /data, credentials, ports 8230/8231 and host mappings. Upgrade peers together. Do not copy development state into stable.

## Limitations
Local retention is limited to eligible single-container backups. No automatic remote retention. Existing identity conflicts are blocked rather than automatically adopted. Nested backup restoration, full remote group restore and selective mapping backup are not introduced here. Monitoring/watchdog tools must not restart workloads during capture. Purge permanently deletes even protected local archives and cancels affected pending retries; runtime recovery records are retained. Trusted LAN only.

Live local and remote capture were demonstrated during development; live restore, offline retry, purge and in-place upgrade have not all been independently verified. Validate on disposable workloads before relying on production recovery.