# Configuration — 0.0.5-beta.1

Run the **same version** on both Unraid hosts. Navigate to `http://YOUR-UNRAID-IP:8240`, sign in with `APP_USERNAME` and the private `APP_PASSWORD` you set in Unraid, and configure the local LAN identity in Settings. Pair the second server using the one-time code from the Servers & pairing page.

Default network settings: host network, HTTP API/Web UI port `8240`, and authenticated transfer receiver port `8241`. These ports should be reachable **only between trusted machines**. No public ingress or router forwarding.

The `/data` mount stores local configuration, generated session keys, pairing credentials, job records, and temporary transfer metadata. Do not upload or check in this directory. Host-path mappings and the Docker socket are necessary for operations but grant sensitive host access.

Application release: **0.0.5-beta.1**. Internal migration protocol: **8** (kept for application compatibility; it is not a published release number).

## Safety controls

| Variable | Default | Purpose |
| --- | --- | --- |
| `HEALTH_TIMEOUT` | 120 seconds | Maximum wait for destination health stabilization (minimum 10). Increase for slow-starting applications. |
| `HEALTH_STABLE_SECONDS` | 15 seconds | Continuous running/healthy period (minimum 3). Must be shorter than HEALTH_TIMEOUT. |
| `TRANSFER_TIMEOUT` | 3600 seconds | Maximum wait for destination backup/restore and other long peer operations. |

Reserve enough free space in the agent's /data filesystem for full copies of existing destination data, plus image archives and single-file staging. Backups are deliberately retained; see RECOVERY.md. Run no external Docker, Unraid autostart, or storage-management operations on migration resources during transfer/recovery.

Manager default appdata: `/mnt/user/appdata/vfe-docker-unraid-manager-dev`. Use a fresh dedicated development directory; never reuse stable appdata. See [development installation](INSTALL-UNRAID.md).
