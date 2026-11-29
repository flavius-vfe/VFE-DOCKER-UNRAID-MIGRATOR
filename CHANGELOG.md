# Changelog

## 0.0.5-beta.1 — development baseline

Based on stable 0.0.4. Separate development identity, ports, template, appdata protection and CI-only beta publication. No new functional changes yet.

## 0.0.4 — Manager naming maintenance

Clean stable container/template/appdata naming; old and new paths protected; updated WebUI branding, documentation and release checks. Existing 0.0.2 and 0.0.3 images remain immutable. No automatic state relocation.

## 0.0.2 — Safety and stability

- Single-file GitHub installation via `templates/my-vfe-docker-unraid-migrator.xml`; prebuilt public GHCR image pulled automatically by Unraid.
 
- Persistent peer-owned destination transactions; backup existing storage, container definitions, and XML before mutation.
- Refuse automatic source restart unless destination cleanup is confirmed; disable Docker restart policy during cutover and recovery.
- Server-wide migration reservations, earlier image preparation, and health/restart stabilization.
- Reject symlinked paths, broad storage roots, overlapping destinations, and nested mounts; isolate single-file transfers.
- Protocol 8; upgrade both agents together.
- Tag-derived GHCR publishing, regression tests, and security scanning.
- Three primary image methods with collapsed advanced options, live registry discovery and exact destination image matching.
- Per-method green/red/amber availability indicators and explicit peer compatibility diagnostics.
- Identical storage mappings transfer once, preserving selected container mount targets; Docker socket reconnection requires approval.
- Detailed destination storage conflict checks in preflight and before backup.
- VFE WebUI branding, favicon, and Unraid Docker icon metadata.
- Status-specific history deletion with protection for active and recovery-required jobs. Deleting a completed record removes its automatic rollback entry point.

## 0.0.1 — Initial public release

- Initial VFE Docker Unraid Migrator publication for Unraid Docker Web UI installation.
- Automated Docker image publishing to GitHub Container Registry.
- Paired-server migration, image transfer, and source data protection.

