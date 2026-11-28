# VFE Docker Unraid Manager

Two independent editions for Unraid. Choose the product that fits your needs; the Backup & Migration Manager does **not** replace the original Migrator.

| | Migration Edition | Backup & Migration Edition |
|---|---|---|
| Product | VFE Docker Unraid Migrator | VFE Docker Backup & Migration Manager |
| Stable release | **0.0.2 — available** | **0.0.3 — being prepared** |
| Current installable version | `0.0.2` | `0.0.3-beta.1` (testing) |
| Docker migration and rollback | Yes | Yes |
| Local/remote backups, schedules, retention | No | Yes |
| Restore and disaster recovery | No | Yes |
| Centralized standalone remote restore | No | Yes |
| Nested migration bind paths | No | Matching parent/child paths |
| Compose | No | Limited stopped single-service data recovery |

## Migration Edition — stable

```
ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.2
```

[Release v0.0.2](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.2) · [Installation](INSTALL-UNRAID.md) · [Original documentation](docs/migration-edition.md) · [Unraid XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.2/templates/my-vfe-docker-unraid-migrator.xml)

## Backup & Migration Edition — stable release in preparation

The complete edition adds backup, recovery and migration capabilities. The current testing image is:

```
ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.3-beta.1
```

[Manager documentation](docs/manager-edition.md) · [Development source](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/tree/development/v0.0.3) · [Current testing XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/development/v0.0.3/templates/my-vfe-docker-unraid-migrator-v003-beta.xml)

The planned stable tag is `0.0.3`; it is not advertised as installable until publication is verified. Existing 0.0.2 users do not need to change anything.

## Installation separation

| Setting | Migration | Manager (current testing / planned stable) |
|---|---|---|
| Container name | vfe-docker-unraid-migrator | vfe-docker-unraid-migrator-v003-beta |
| WebUI | HTTP 8210 | HTTP 8230 |
| rsync | 8211 | 8231 |
| Appdata | /mnt/user/appdata/vfe-docker-unraid-migrator | /mnt/user/appdata/vfe-docker-unraid-migrator-v003-beta |

The manager keeps its established name and appdata path initially to avoid losing existing pairings. Stop the other edition on participating hosts before operating either; separate appdata does not coordinate all operations. Pair matching editions and versions only. Both operate over trusted LAN HTTP/rsync without HTTPS requirements. Docker socket access is powerful; do not expose the WebUI or transfer ports publicly. Archive files may contain secrets.

[Release and maintenance policy](docs/release-policy.md) · [Security](SECURITY.md) · [Issues](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/issues)

MIT license.
