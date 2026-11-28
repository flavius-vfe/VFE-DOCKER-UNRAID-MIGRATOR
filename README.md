# VFE Docker Unraid Manager

Two independent stable product editions for Unraid. Choose the product that fits your needs; the Backup & Migration Manager does **not** replace the original Migrator.

## Feature comparison

| Functionality | Migration Edition | Backup & Migration Edition |
|---|:---:|:---:|
| Release version | `0.0.2` | `0.0.3` |
| Release channel | **Stable** | **Stable** |
| Docker migration | ✅ | ✅ |
| Image transfer | ✅ | ✅ |
| Server pairing | ✅ | ✅ |
| Migration rollback | ✅ | ✅ |
| Nested migration mappings | ❌ | ✅¹ |
| Local backup | ❌ | ✅ |
| Remote backup | ❌ | ✅ |
| Scheduled backup | ❌ | ✅ |
| Backup retention | ❌ | ✅ |
| Backup integrity verification | ❌ | ✅ |
| Container restoration | ❌ | ✅ |
| Centralized remote restoration | ❌ | ✅² |
| Disaster recovery | ❌ | ✅ |
| Docker Compose data recovery | ❌ | Limited³ |
| Free and open source | ✅ | ✅ |

¹ Matching parent/child bind paths in migration; nested backup restoration remains unsupported.

² Remote execution is limited to new standalone containers with unused storage.

³ Stopped single-service Compose projects, matching local data-only recovery.

## Migration Edition — stable

```
ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.2
```

[Release v0.0.2](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.2) · [Installation](INSTALL-UNRAID.md) · [Original documentation](docs/migration-edition.md) · [Unraid XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.2/templates/my-vfe-docker-unraid-migrator.xml)

## Backup & Migration Edition — stable

The complete edition adds backup, recovery and migration capabilities. Its independent stable image tag is:

```
ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.3
```

[Release v0.0.3](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/releases/tag/v0.0.3) · [Unraid XML](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.3/templates/my-vfe-docker-unraid-migrator-v003-beta.xml) · [Manager documentation](docs/manager-edition.md) · [Stable source](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/tree/release/backup-manager) · [Development source](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/tree/development/v0.0.3)

Both stable images are published. Existing 0.0.2 users do not need to change anything. The development tag `0.0.3-beta.1` remains a separate testing channel, not the stable Manager installation. The Manager template retains its historical container name and appdata path for compatibility; the `-beta` suffix in those paths does not indicate the release channel.

## Clean Manager naming (0.0.4 maintenance release)

The next stable Manager release uses `vfe-docker-unraid-manager` as its container name, `/mnt/user/appdata/vfe-docker-unraid-manager` as its default appdata, and `my-vfe-docker-unraid-manager.xml` as its template. Ports remain 8230/8231. [Check publication status](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/actions/runs/46198779048) before installing 0.0.4. The current published 0.0.3 template and image remain unchanged.

Existing users can keep their existing appdata and name when upgrading. For a clean rename, follow the [verified-copy upgrade procedure](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/release/backup-manager/INSTALL-UNRAID.md); never delete the old directory or run both copies of the same server identity.

## Installation separation (published 0.0.2 and 0.0.3)

| Setting | Migration | Manager (stable edition) |
|---|---|---|
| Container name | vfe-docker-unraid-migrator | vfe-docker-unraid-migrator-v003-beta |
| WebUI | HTTP 8210 | HTTP 8230 |
| rsync | 8211 | 8231 |
| Appdata | /mnt/user/appdata/vfe-docker-unraid-migrator | /mnt/user/appdata/vfe-docker-unraid-migrator-v003-beta |

**Why does the stable Manager still have `-beta` in its container name and appdata?** These are historical installation identifiers, not the Docker image version. The published stable 0.0.3 template intentionally keeps them so existing beta installations can upgrade in place without switching to an empty configuration directory. Do not rename or delete the existing appdata folder just to remove the suffix. A clean naming transition requires a separately validated template and upgrade procedure.

 Stop the other edition on participating hosts before operating either; separate appdata does not coordinate all operations. Pair matching editions and versions only. Both operate over trusted LAN HTTP/rsync without HTTPS requirements. Docker socket access is powerful; do not expose the WebUI or transfer ports publicly. Archive files may contain secrets.

[Release and maintenance policy](docs/release-policy.md) · [Security](SECURITY.md) · [Issues](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/issues)

MIT license.
