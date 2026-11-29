# Independent edition release policy

- Migration Edition: main is its maintained source branch. Existing release v0.0.2 and image :0.0.2 are immutable by policy; never rebuild or overwrite them. Future migration fixes use a new unique version/tag.
- Backup & Migration Edition: development/v0.0.6 is the next development branch; release/manager-v0.0.5 is the independent stable release branch. Current stable Manager release is 0.0.5. Version 0.0.4 remains immutable for rollback. Version 0.0.3 is superseded and retained solely as historical release. Never merge manager application code into main.
- Numbered versions are unique across editions. Proposed moving tags migration-stable and manager-stable are optional, not currently published by this preparation. Do not use a shared latest tag to switch editions.
- Before release: verify both CI workflows, test disposable and real recovery including rollback, validate template and version metadata, verify existing stable image digest, check package visibility, and publish a new version only if absent. Verify the new manifest and unchanged prior stable image digests before updating public documentation.
- Keep separate templates and appdata; do not run conflicting operations through multiple agents. No HTTPS requirement for LAN operations.
- GitHub releases and Community Applications entries must identify the edition explicitly. CA submission/acceptance is separate from storing XML in GitHub.

- Manager 0.0.4 naming maintenance uses a new numbered release, protecting both historical appdata and the clean Manager path. Publishing succeeded, including comparisons confirming that both previously published registry manifests remained unchanged. Historical templates remain valid for their respective releases.

- Manager 0.0.5 passed publication workflow including tests, security scans and previous image manifest comparisons. Never overwrite v0.0.5 or image :0.0.5. Development 0.0.6-beta.1 must not publish stable tags. Main remains Migration Edition code.
