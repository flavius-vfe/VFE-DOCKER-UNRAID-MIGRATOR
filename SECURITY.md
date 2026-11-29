# Security and privacy

- This release archive includes **source and configuration templates only**. It must never include your actual `APP_PASSWORD`, pairing secrets, session keys, server state, logs, database or host appdata.
- The included Docker XML deliberately leaves `APP_PASSWORD` **blank** and marks it as masked. Set a unique secret through Unraid for each installation.
- `/data` is generated on the Unraid host at runtime; do not commit, publish or share it.
- The app has significant host control through `/var/run/docker.sock` and writable `/mnt` access. Only install on servers you administer.
- Use a **trusted LAN**, restrict access to ports 8210/8211, and never port-forward them directly to the internet. The built-in UI uses HTTP by default; use a secure network or trusted TLS reverse proxy if needed.
- Do not publish container logs, Unraid templates exported after passwords were entered, or diagnostic archives without reviewing them for secrets.
- `.gitignore` and `.dockerignore` block common secret/state filenames, but cannot detect every custom secret. Review changes before every public push.
- Report security problems privately to the repository owner rather than posting credentials or sensitive logs in public issues.

## 0.0.2 transaction data

- Destination backup copies and journals under `/data/transactions` may contain application credentials, database contents, and templates. Treat these like production backups; restrict access and never publish them.
- The application rejects symlinked host path components and nested mounts and isolates single-file rsync targets. These checks do not sandbox a hostile local administrator or a compromised paired agent; Docker socket access remains host-equivalent. Do not alter filesystem mounts or run other writers during migrations.
- HTTPS is supported for peer URLs via an externally configured trusted TLS proxy. Default HTTP and rsync daemon data remain unencrypted; a trusted isolated LAN or encrypted tunnel is still required.
- The CI workflow scans the built image for high/critical vulnerabilities and scans the source tree for secrets. Review findings and update base images and packages before release.

## Manager Edition

Current stable Manager: 0.0.5, ports 8230/8231. See [Manager security documentation](https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/blob/v0.0.5/SECURITY.md). Migration Edition 0.0.2 remains independent. Manager purge permanently deletes protected local archives; keep independent backups.
