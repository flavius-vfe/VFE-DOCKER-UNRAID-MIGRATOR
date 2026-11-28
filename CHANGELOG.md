# Changelog

## 0.0.2 — Safety and stability (development)

- Single-file GitHub installation via `templates/my-vfe-docker-unraid-migrator.xml`; prebuilt public GHCR image pulled automatically by Unraid.
 
- Persistent peer-owned destination transactions; backup existing storage, container definitions, and XML before mutation.
- Refuse automatic source restart unless destination cleanup is confirmed; disable Docker restart policy during cutover and recovery.
- Server-wide migration reservations, earlier image preparation, and health/restart stabilization.
- Reject symlinked paths, broad storage roots, overlapping destinations, and nested mounts; isolate single-file transfers.
- Protocol 7; upgrade both agents together.
- Tag-derived GHCR publishing, regression tests, and security scanning.

## 0.0.1 — Initial public release

- Initial VFE Docker Unraid Migrator publication for Unraid Docker Web UI installation.
- Automated Docker image publishing to GitHub Container Registry.
- Paired-server migration, image transfer, and source data protection.

