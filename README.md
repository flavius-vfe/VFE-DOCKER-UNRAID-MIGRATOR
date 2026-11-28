# VFE Docker Backup & Migration Manager — 0.0.4

Independent stable Manager Edition; not a replacement for Migration Edition 0.0.2.

[Public edition comparison](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR) · [Installation and safe naming transition](INSTALL-UNRAID.md) · [Configuration](CONFIGURATION.md) · [Recovery](RECOVERY.md) · [Security](SECURITY.md)

Image: `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.4` (use after successful publication). Clean template: [templates/my-vfe-docker-unraid-manager.xml](templates/my-vfe-docker-unraid-manager.xml).

Migration, local/remote backups, scheduling, retention, verified archives and standalone remote restore. Matching nested migration bind paths are supported. Nested backup restore, remote migration log deletion and legacy archive import remain unavailable. Compose support is limited to stopped single-service data recovery. See [0.0.3 stable notes](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.3) and [development history](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/development/v0.0.3/README.md).

Use trusted LAN HTTP/rsync, matching versions, and independent backups. Never run overlapping operations with the other edition.
