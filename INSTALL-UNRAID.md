# Install or upgrade Manager 0.0.5

Fresh install: use [stable Unraid XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.5/templates/my-vfe-docker-unraid-manager.xml) after publication. Save it under /boot/config/plugins/dockerMan/templates-user/ and select vfe-docker-unraid-manager in Docker > Add Container. Set a unique password. Defaults: HTTP 8230, rsync 8231, /data mapped to /mnt/user/appdata/vfe-docker-unraid-manager.

Upgrade 0.0.4: finish active operations and resolve recovery, stop other editions, save agent appdata and independent backups, then edit the Repository to ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.5 and Apply. Preserve existing container name, /data, ports, credentials and mounts. Upgrade all peers together. Do not delete existing backup directories or identity markers. Verify pairing, schedules, inventory and recovery on disposable workloads. For older naming transitions see [0.0.4 guide](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/v0.0.4/INSTALL-UNRAID.md).

Rollback: stop the agent after resolving jobs, restore the saved pre-upgrade agent state if necessary, and use the original image. Do not assume newer journals are compatible with older software. Keep backups independently. Never run competing agents against the same workloads.

Use trusted LAN only. Docker socket and writable host storage provide powerful host control. Disable conflicting watchdog restart actions during backups.