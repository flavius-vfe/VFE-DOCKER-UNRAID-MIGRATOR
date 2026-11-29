# VFE Docker Unraid Manager

Two independent stable product editions for Unraid. Choose the product that fits your needs; the Backup & Migration Manager does **not** replace the original Migrator.

## Feature comparison

| Functionality | Migration Edition | Backup & Migration Edition |
|---|:---:|:---:|
| Release version | `0.0.2` | `0.0.5` |
| Release channel | **Stable** | **Stable** |
| Docker migration | ✅ | ✅ |
| Image transfer | ✅ | ✅ |
| Server pairing | ✅ | ✅ |
| Migration rollback | ✅ | ✅ |
| Nested migration mappings | ❌ | ✅¹ |
| Local backup | ❌ | ✅ |
| Remote backup | ❌ | ✅ |
| Scheduled local backup | ❌ | ✅ |
| Scheduled remote backup | ❌ | ✅ |
| Offline destination fallback and automatic retries | ❌ | ✅ |
| Duplicate remote transfer protection | ❌ | ✅ |
| Parallel runtime recovery and live countdown | ❌ | ✅ |
| Failed backup deletion and explicit local purge | ❌ | ✅ |
| Responsive backup and schedule interface | ❌ | ✅ |
| Backup retention | ❌ | Limited⁴ |
| Backup integrity verification | ❌ | ✅ |
| Container restoration | ❌ | ✅ |
| Centralized remote restoration | ❌ | ✅² |
| Disaster recovery | ❌ | ✅ |
| Docker Compose data recovery | ❌ | Limited³ |
| Free and open source | ✅ | ✅ |

¹ Matching parent/child bind paths in migration; nested backup restoration remains unsupported.

² Remote execution is limited to new standalone containers with unused storage.

³ Stopped single-service Compose projects, matching local data-only recovery.

⁴ Eligible single-container local backups only; no automatic remote retention. Pending remote copies are protected except during explicitly confirmed purge.

## Migration Edition — stable

```
ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.2
```

[Release v0.0.2](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.2) · [Installation](INSTALL-UNRAID.md) · [Original documentation](docs/migration-edition.md) · [Unraid XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.2/templates/my-vfe-docker-unraid-migrator.xml)

## Backup & Migration Edition — stable

The complete edition adds backup, recovery and migration capabilities.

```
ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.5
```

[Release v0.0.5](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.5) · [Unraid XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.5/templates/my-vfe-docker-unraid-manager.xml) · [Manager documentation](docs/manager-edition.md) · [Stable source](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/tree/v0.0.5)

## Installation settings

| Setting | Migration Edition | Backup & Migration Edition |
|---|---|---|
| Container name | `vfe-docker-unraid-migrator` | `vfe-docker-unraid-manager` |
| WebUI | HTTP 8210 | HTTP 8230 |
| rsync | 8211 | 8231 |
| Appdata | `/mnt/user/appdata/vfe-docker-unraid-migrator` | `/mnt/user/appdata/vfe-docker-unraid-manager` |
| Unraid XML | `my-vfe-docker-unraid-migrator.xml` | `my-vfe-docker-unraid-manager.xml` |

Only **0.0.2** and **0.0.5** are the current recommended stable editions. Older Manager releases are historical, not recommended for new installs. Existing Manager users can upgrade in place by retaining their current container name and appdata mapping; for an optional clean rename, follow the [safe upgrade guide](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/v0.0.5/INSTALL-UNRAID.md). Never delete existing appdata merely to change the name.

Stop the other edition on participating hosts before operating either; separate appdata does not coordinate all operations. Pair matching editions and versions only. Both operate over trusted LAN HTTP/rsync without HTTPS requirements. Docker socket access is powerful; do not expose the WebUI or transfer ports publicly. Archive files may contain secrets.

[Release and maintenance policy](docs/release-policy.md) · [Security](SECURITY.md) · [Issues](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/issues)

MIT license.

Previous Manager [v0.0.4](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.4) remains available for rollback. Review [release notes](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/v0.0.5/RELEASE-MANAGER.md) for testing scope and limitations. The destructive purge deletes even protected local backups; maintain independent copies. Disable conflicting external watchdog recovery during capture.
