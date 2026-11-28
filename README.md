# VFE Docker Unraid Migrator

**Version 0.0.2 — safety and stability**

Move a Docker container and its persistent data between two paired Unraid servers over a trusted LAN. Install the same agent on **both** servers.

## Install from GitHub — one XML file, no terminal required

After the v0.0.2 release image is published publicly on GHCR:

1. Download [my-vfe-docker-unraid-migrator.xml](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.2/templates/my-vfe-docker-unraid-migrator.xml) from GitHub (or use the [template in this source tree](templates/my-vfe-docker-unraid-migrator.xml)).
2. In the Unraid File Manager, upload the XML to `/boot/config/plugins/dockerMan/templates-user/` on each server. Keep its filename unchanged.
3. Open **Docker → Add Container → Template**, select **vfe-docker-unraid-migrator** under User templates, enter a unique Web Password, verify the paths and click **Apply**.
4. Unraid pulls `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.2` automatically and starts the application. Open `http://YOUR-UNRAID-IP:8210`, configure the LAN IPs and pair the servers.

The XML contains all required mappings, variables and defaults. No Python files, Dockerfile, scripts, manual image build or additional downloads are required on Unraid. The prebuilt Docker image is downloaded automatically from GitHub Container Registry. See [INSTALL-UNRAID.md](INSTALL-UNRAID.md) for details.

## Capabilities

- Pair two agents with a one-time code and migrate in either direction.
- Review source container configuration, persistent paths, named volumes and port conflicts.
- Choose registry image pull, existing destination image or verified image archive transfer.
- Perform staged rsync then final sync while the source container is stopped.
- Keep the source data by default for rollback.

## Security

Do not expose the Web UI or transfer port directly to the internet. The Docker socket and host storage bindings grant privileged access to the Unraid host. Choose a **different, strong Web Password** on each server. This repository contains no preconfigured passwords, pairing secrets, session state or production appdata. Live secrets are generated/stored in the mounted `/data` directory at runtime and must stay private. See [SECURITY.md](SECURITY.md).

## Documentation

- [Install from Unraid Docker management](INSTALL-UNRAID.md)
- [Settings and pairing](CONFIGURATION.md)
- [Security](SECURITY.md)
- [Initial release changelog](CHANGELOG.md)

License: MIT.

## Safe migration in 0.0.2

- One migration per participating server; reservations and backup journals survive agent restarts.
- Destination images are prepared before the source is stopped. Existing destination files, named-volume contents and template XML are backed up before overwrite or replacement. Replaced destination containers are retained stopped under a `vfe-backup-<job-id>` name, with automatic restart disabled.
- A successful cutover requires Docker health/readiness stabilization and a committed destination transaction. If cleanup or commit cannot be confirmed, the job becomes `recovery_required`; the source is not restarted automatically.
- Upgrade **both agents** to protocol 7 before migrating. Read [RECOVERY.md](RECOVERY.md) before using replacement or rollback features.

Release status: the 0.0.2 branch must pass CI and two-server integration tests before a release tag is published.

## Beta testing (0.0.2-beta.1)

The development branch CI publishes the beta tag only after syntax checks, tests and security scans pass. Download [the beta XML](templates/my-vfe-docker-unraid-migrator-beta.xml), upload it to the Unraid user templates directory, and select the beta container in Add Container. Set a unique password and Apply. Web UI port 8220, transfer port 8221, and separate beta appdata are preconfigured. Stop the production migrator on both hosts before using the beta; locks are not shared across versions. Test disposable workloads only. The beta does not change the stable tag or main branch. If GHCR is private, the owner must make the package public before anonymous Unraid pulls work.

### Revised beta.1

Update both agents together (protocol 8). The beta tag is intentionally reused for testing; force-update both hosts after CI succeeds. Image checks are advisory for authentication/network failures; identical local images are recommended. Duplicate identical storage mappings share a transfer. Docker sockets are optional and require explicit approval. Storage conflicts are reported before transfer and checked again before backup.

Image discovery: every analyzed container displays its actual installed source image, size, matching destination image and per-method availability. Advanced tags are collapsed by default. Refresh checks before preflight after changing the image reference. Registry manifest checks do not guarantee architecture compatibility or eventual download permission.

Image check troubleshooting: available methods are green, missing references red, and network/authentication problems amber. If a peer lacks the new discovery endpoint, the UI identifies that server and falls back to authenticated inventory checks where possible. Registry availability remains unverified on older destination agents; force-update both agents.

### Branding and history logs

The supplied VFE shield SVG and 64-pixel PNG are bundled in the WebUI. Migration history includes **Clear all logs**, which permanently clears stored messages for terminal jobs on the current agent while preserving job/rollback metadata and protecting active and recovery-required jobs. Repeat on the other server to clear its logs. Docker daemon stdout logs and transaction journals are not deleted.

### Migration history deletion and Unraid Docker icon

Delete failed log removes failed job records and logs. Delete completed / rolled back removes those terminal records; individual Delete is also available. Deleting completed records disables their automatic rollback from history. No container, appdata or destination transaction backup is removed. Active and recovery-required jobs remain protected. Delete on the source server that stores the record. For an existing Unraid container, edit it in Advanced View and set Icon URL to https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/dba15b67094be42c1ab84a45a85652e59c196474/web/icons/icon-64.png then Apply; an image update alone may not replace the existing template or icon cache. The Docker image and both templates now include the icon metadata.

## Stable 0.0.2 installation

The stable image tag is `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.2`. The official release is published only after its release image passes tests and the vulnerability and secret scans. Upgrade both agents together (protocol 8) when no migration or recovery is active. Back up agent appdata first, keep the existing `/data` mapping and port settings when upgrading an installed instance, and test disposable workloads before important migrations. The beta tag remains separate. Use the release-tagged [stable Unraid template](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.2/templates/my-vfe-docker-unraid-migrator.xml) after release publication.

## 0.0.3-beta.1 backup foundation

Experimental local backups, gzip archives, SHA-256 verification, optional exact image capture, private manifests, and backup history. Requires the shared host /var/lock bind from the new beta template. Stop production migrator and other backup schedules before testing. Remote storage, restore, retention, scheduling, Compose/VPN dependency groups, and legacy archive compatibility are not enabled yet. Failed partial archives are retained for diagnosis. Do not rely on this beta as your only backup.

### Dated per-container backups (0.0.3-beta.1 revision)

New archives use `<backup root>/<source server>/<container>/<UTC YYYY-MM-DD_HH-MM-SS>_<short job id>/`. Each version has a manifest, checksums, container metadata, network blueprint, optional XML and image, and categorized mount archives. Shared exact source paths within a container are archived once; cross-container deduplication is deferred. Group JSON references versions without duplicating them. Backup history discovers schema-2 directories at a selected root and supports search, checksum verification and guarded single-version deletion. Multi-container group deletion, legacy schema-1 import, remote storage, retention, pinning and restore are not enabled. Checksums detect accidental corruption, not malicious modifications. Never expose backup directories publicly.

### Local restore preview

Backup history now supports restoring existing same-image containers on the original server, with unchanged ordinary bind directories only. Verify checksums before staging, reject archive traversal, links and special files, retain original directories beside restored paths, and attempt rollback if replacement or runtime validation fails. Interrupted restore records block new operations and require manual recovery. Named volumes, missing containers, alternate image versions, remote restore, group restore, symlink archives and Compose/VPN dependency groups are not supported. Test on disposable containers only. Restore staging/original folders are retained and require manual inspection and cleanup.

### Backup automation preview

Local daily, weekly and monthly UTC schedules are persisted in appdata. New profiles start disabled, use selected container IDs and skip busy/missed slots without replay. Schedule deletion preserves archives. Per-profile retention only removes verified older single-container versions produced by that same profile after a newer version has completed archive verification and runtime recovery. Manual backups and multi-container groups are not automatically pruned. Pin/unpin protects individual versions from deletion in this agent; pins are stored in appdata, not portable across agents. Stop other backup/migration agents before enabling schedules. Custom cron, hooks, remote schedules and dependency groups remain future work.

### Missing container recovery preview

Local restore can recreate a missing standalone container with standard networking, ordinary bind directories, archived configuration and exact image identity. It reuses an installed image, loads an archived image, or pulls the configured registry reference only if the exact image ID is recovered. Explicit approval is required to reconnect a Docker socket. Existing templates are retained, missing templates restored from verified XML where present. Named volumes, custom networks, Compose, VPN dependencies and remote restore are still excluded. Test with disposable workloads only.

### Named-volume restore preview

Local restore supports existing standard Docker named volumes with the original volume name and mountpoint. A missing volume must be created manually first. Non-local/custom-driver, shared, changed or mounted volume storage is rejected. The original volume data is copied to a recovery snapshot before rsync replacement; the Docker volume directory itself is preserved. Container recreation uses the volume name instead of converting it into a host bind. Live recovery testing is still required.

### Remote backup replication preview

Select a paired destination in Backup. The local verified backup is always retained; the source resumes before remote copying. The remote root must already exist and be dedicated to backup storage. The destination uses a signed peer reservation, source-IP-restricted temporary rsync receiver, signed manifest digests and checksum verification before publishing dated versions. Browse the destination agent's Backup history to discover copies. Remote status is separate from local success. Unencrypted HTTP/rsync: trusted isolated LAN only. Remote scheduling, remote restore, retry of interrupted transfers, and cleanup of partial receive/send directories remain manual or unsupported. Update both agents to the same beta build before use.

### VPN kernel module runtime mounts

The exact bind `/lib/modules:/lib/modules` is a host runtime dependency, not backup data. It is recorded in manifests and never archived; the original container configuration remains recorded. A deleted container can reconnect this mount read-only after explicit approval and a destination running-kernel module availability check. For that recreation check, existing beta installations need an optional read-only path mapping from host `/lib/modules` to agent `/host/lib/modules`. Backup itself does not need this new mapping. Other system paths remain blocked. VPN namespace dependency groups are still unsupported.

### Remote destination creation and cross-server recovery preview

Remote backup preflight creates a missing dedicated destination directory under an existing mounted storage root before source shutdown. Missing disks/pools, overlapping workloads and unsafe paths remain blocked. Local and remote outcomes are displayed separately. A verified backup already copied to a paired server can be recovered there with explicit approval, provided its name and destination bind paths are unused (existing named volumes must be empty). The recovered container is left STOPPED with Docker restart disabled to avoid simultaneous operation; disable Unraid autostart and fence the original before manual startup. This is recovery from a locally accessible replicated archive, not arbitrary remote archive browsing or remote restore orchestration. No path remapping or automatic failover yet. Existing local copies from failed transfers remain intact; retry by creating a new backup.

### VPN dependency-aware backup preview

Select the entire network namespace group (provider and all consumers). Preflight resolves Docker container names/IDs, rejects incomplete groups and cycles, and displays stop and recovery order. Consumers stop before providers; providers recover before consumers, with health checks where available. Dependency identities are retained in individual manifests and local/replicated group manifests. Group restore, Compose, legacy links and volumes-from are still excluded. Schedule profiles must select the complete group. This is not a VPN leak test; validate on disposable containers first.

### Live backup and restore operations

Backup history refreshes operation status every two seconds while the view is open. It displays current phase, container or storage item, phase-level counts, estimated rsync transfer progress and a persisted event log. Long-running archive/image operations use indeterminate progress rather than fabricated percentages. Clear operation logs hides terminal records and removes their displayed event history while preserving internal retention ownership, archive paths and recovery metadata. Active and recovery-required operations are protected. Group restore remains a future milestone.

### Stopped VPN group recreation preview

Restore group validates every member of a dated group manifest, stages exact images and independent unused bind directories, and recreates missing containers provider-first with dependent NetworkMode rewritten to the new provider ID. All containers remain stopped with restart disabled. Fence original workloads and disable Unraid autostart before starting manually in provider-first order. Existing containers, existing data paths, named volumes, shared storage, Compose and automatic group startup are excluded. A partial failure retains the journal and data for manual recovery; automatic group rollback and template restoration are not implemented. Live progress is shown in Backup history.

### Cross-server existing appdata recovery

For missing destination containers, existing independent bind directories can now be explicitly approved for preservation and replacement. The exact path list must match at start and immediately before mutation. Existing containers, shared storage, unsafe paths and nonempty named volumes remain blocked. Original directories are renamed into unique adjacent recovery paths and shown in operation history; no merge is performed. Cross-server containers remain stopped with restart disabled. Group recovery still requires unused storage; it now repeats preflight after staging and rechecks runtime approval. Group automatic rollback remains pending.

### Optional permanent deletion after cross-server recovery

For missing cross-server containers with existing unused bind directories, choose Preserve (default safe option) or Delete existing data. Deletion requires typing DELETE ORIGINAL DATA, exact path approval and successful stopped-container recreation before cleanup. The original data remains available for rollback until the restore is committed; cleanup never triggers rollback after deletion begins. Cleanup failures are reported separately. The recovered container is not runtime-health-tested because it remains stopped. Backup archives are retained. Existing containers, shared storage and named volumes are not eligible for this deletion option.

### Transactional group rollback preview

On a caught group restoration failure, the agent removes only stopped containers labeled with the current restore job, in reverse dependency order, and returns installed bind directories to their private staging locations after validating directory identity and container usage. No recovered files are deleted. Running or unrelated containers, external network consumers, conflicting paths and uncertain ownership block rollback and require manual recovery. Interrupted jobs across agent restarts still require manual recovery; automatic startup and cleanup are intentionally not enabled.

### Existing cross-server container recovery

A same-name existing standalone destination container can now receive backup data if its image ID and archived mount mappings match. Explicit confirmation binds approval to the destination container ID. Existing configuration is retained, original appdata preserved, and destination left stopped with restart disabled. Failure attempts restoration of prior data and runtime. Destructive replacement, alternate-name recovery and different-image replacement are not enabled for existing containers. Disable Unraid autostart and fence source before starting.

### Alternate-name recovery preview

Restore as new creates a stopped standalone bridge-network container with a user-selected unused name and separate unused bind directories suffixed with -restore-<name>. Published ports are deliberately removed, not automatically reassigned; configure unique ports before startup. Original container and data are untouched. No XML template is generated for the alternate name. Named volumes, host/custom networking, Compose and group recovery are excluded. Live testing required.

### Alternate restore configuration

Restore as new now opens a configuration dialog for editable bind destinations and optional host port mappings. Only unused nonoverlapping storage and archived container ports are allowed. Port reservations of existing Docker containers are checked, including stopped containers; non-Docker services are not checked. Bindings use all IPv4 interfaces and default to no published ports. Preflight repeats before mutation. The recovered container remains stopped. Custom networks, XML generation and destructive container replacement remain unsupported.

### Transactional container replacement preview

Replace container restores archived image/configuration into the original name while stopping and renaming the existing standalone bridge container. Matching bind mappings are required; previous appdata and original container are retained. Typed REPLACE CONTAINER confirmation binds approval to the original ID. Replacement remains stopped with restart disabled; original must not be started against restored paths. Existing XML retained. Failures attempt to restore original name, data and runtime. Permanent deletion of the preserved container is deliberately deferred until live validation. No named volumes or dependency groups. Test only on disposable containers.

### Permanent replacement preview

Delete and replace requires REPLACE CONTAINER and DELETE PREVIOUS CONTAINER confirmations. The original container and data remain intact until the replacement is created stopped; then the journal is committed before cleanup. The old container is removed without deleting Docker volumes and approved previous bind-directory contents are removed using existing ownership checks. A cleanup exception never triggers rollback after deletion begins. The replacement is not runtime-health-tested; use preservation for important workloads. Existing XML is retained. Live testing required.

### Recovered Unraid template preview

Alternate and replacement restores regenerate archived XML with the recovered name, mount paths, selected port bindings and environment variables. Stale WebUI URLs, template update URLs and legacy mapping sections are cleared. Opaque custom arguments, complex port bindings or missing archived XML require manual review. New templates are installed only if the target is unused; existing templates are retained and a private candidate is written under agent /data/backup-jobs. Operation history reports the result. The XML repository remains the original tag (not an immutable guarantee); inspect the recovered configuration before using Unraid Edit/Apply. Not all Docker runtime options are expressible by the regenerated template. No autostart configuration is changed.

### Explicit restore destination

Backup history distinguishes backup origin from the server accessing the backup folder and executing restoration. Every restore method confirms the current server and submits its server ID; the backend rejects missing or mismatched IDs at start and worker preflight. Paired WebUI shortcuts open the destination agent, where available backups must be discovered separately. This does not transfer archives or launch remote restore jobs. New restore history records origin and destination; old records remain unchanged. Update both agents and refresh browser assets.

### Context-aware recovery and network mapping

Restore opens an inventory-aware method dialog. Missing destination containers do not offer replacement; groups are offered only when multiple catalog members exist. New standalone containers can explicitly select an existing local bridge, macvlan, ipvlan or none network with automatic addressing. Network identity is revalidated; old IP, aliases and published ports are not copied when mapping. Optional published ports are supported on bridge only. Containers remain stopped. Host conversion, static IP, multi-network recovery and custom network creation remain unsupported. Replacement eligibility is still validated by preflight. Review application networking before startup.

### Optional static IPv4 recovery

The destination network chooser lists IPv4 subnets and allows an explicit static address on supported user-defined bridge, macvlan and ipvlan networks. Automatic assignment remains the default. The backend checks subnet membership, reserved gateway/network/broadcast/auxiliary addresses and Docker allocations (including configured addresses on stopped containers), repeats preflight and rechecks before creating a stopped container. The user must confirm that the address is unused on the entire LAN and reserved outside DHCP; Docker inventory cannot establish LAN-wide availability. The regenerated Unraid template records the requested IP when supported. Static IPv6, host conversion, network creation and multi-network recovery remain unsupported.

### Create a destination bridge network

The restore chooser can explicitly create a new private Docker bridge with an unused name and a user-supplied RFC1918 IPv4 subnet (/24–/28). The backend checks existing Docker subnets and routes visible in the agent namespace, repeats validation before creation, and verifies the created network's job label and ID. Users must confirm other LAN/VPN routes do not overlap. The network is created only during an approved restore, not during preflight, and retained on success or failure to avoid deleting a network another workload may have acquired. Network creation attempts are recorded in history. Automatic addressing only for newly created networks; existing networks support the prior static IPv4 option. Physical LAN/macvlan/ipvlan network creation and multi-network recovery remain unsupported.

### Multiple network attachments preview

Standalone missing-container and alternate-name restores can map 2–8 archived networks one-to-one onto distinct existing user-defined local bridge networks. The primary network is preserved by mapping; automatic IP assignment only, with no archived aliases or static addresses. All destination identities are rechecked before creation, and Docker inspection must retain the requested attachments. The container remains stopped. No incomplete Unraid XML is generated for multi-network containers; review manually before Edit/Apply. Default bridge, host, macvlan/ipvlan multi-attachments, network creation during multi-network recovery, Compose and dependency groups are excluded. Live Docker Engine compatibility testing required.

### Configuration fidelity correction

For backups whose image reference is an image ID, use the verified archived XML repository when available. Use that tag for container creation only if it resolves locally to the exact archived image ID; otherwise retain ID-based creation. Verify the resulting image and expected mounts. An exact Docker socket mapping present in archived XML but missing in Docker inspect can be explicitly opted into for new containers; it grants host-level control. Ports remain opt-in for remapped/alternate recovery. Regenerated XML variables are visible as requested; protect access to templates because secrets are not masked. Existing recovered containers are not modified automatically.

### Restore configuration comparison

Every supported restore method now displays archived and proposed configuration side by side, with a current destination column when applicable. Group restores show each member. Existing name/network/storage/port configuration steps remain the editing workflow; the final comparison is read-only. Environment values are visible and the preview is not persisted in operation logs. Approval includes a deterministic configuration digest, rechecked at start, worker preflight and after staging. Changes require a fresh review. This is a configuration preview, not a full Docker runtime equivalence guarantee; arbitrary environment editing, repository editing and full post-restore comparison remain future work.

### Inline comparison edits

New and replacement standalone recovery supports editing existing environment values (visible), repository references that already resolve locally to the exact archived image, CPU shares, NanoCPUs and memory. Each editable field has a reset-to-backup control. Edits require another server-generated preview before approval. Existing-container data-only and group recovery remain read-only. No new environment keys or arbitrary image changes. New-container verification checks expected environment values, published ports and resource limits in addition to image and mounts; mismatch triggers rollback before commit. Resource limits may not be representable in regenerated Unraid XML; review before Edit/Apply. Secrets are not included in verification messages.

### Restore verification reports

New standalone and group container recreation records field-level verification results before startup or destructive cleanup. Checks include exact image, name, expected mounts and access, environment, ports, network mode, selected network attachments and configured static IPv4, resources, supported process/security settings and stopped/restart-disabled state. Mismatches trigger existing rollback handling. Logs contain only field names and outcomes, not environment values. This is a creation-time report, not runtime health verification or full Docker equivalence. Data-only existing-container restoration remains unchanged. Edited configurations and template-socket recovery use template regeneration rather than copying stale XML. Existing XML is still retained for review.

### Inline Restore Manager

Backup history Restore opens one inline panel for method, destination network, name, storage, ports, configuration comparison, editable environment/resource fields, approvals and live job status. All current server-side validations remain in place. Advanced settings and environment are collapsible. Existing supported restore modes are retained. No remote execution is introduced: destination is the current agent. Optional metadata adaptation updates existing HOST_HOSTNAME and HOST_CONTAINERNAME entries before user edits. Validation errors stay in the panel; changing method/network invalidates the draft. Destructive phrases and runtime dependency approvals are still mandatory where applicable. Live browser testing is required.

Restore Manager automatically prepares the initial configuration preview and refreshes it when basic settings change. Complete configuration before clicking Validate configuration once; the final validated plan reveals safety approvals and Start restoration remains disabled until those approvals are complete. Configuration edits invalidate validation. Changing basic settings resets detailed edits. The deletion phrase appears only for destructive data policy. Original single published ports are suggested for remapped recovery and validated on submission; clear the field to disable publication. Preview requests still use read-only server planning and may report conflicts before final validation.

### Application access and runtime dependencies

Every restore comparison includes declared container service ports separately from published host ports, and supported host runtime dependencies. The manager shows expected direct-IP or published endpoints where known; no connectivity or listening service is implied. Missing archived dependencies and XML-only Docker socket mappings are flagged. Existing explicit socket approvals and network restrictions remain unchanged. Regenerated XML retains a recognizable archived HTTP(S) WebUI only when its declared TCP port and destination access model can be resolved; ambiguous URLs remain blank for manual review. No application-specific port guesses are made.

### Centralized remote restore discovery (stage 1)

The Restore Manager can check a selected backup against a paired server's backup folder using the existing signed peer protocol. Both copies must pass archive verification and their manifest bytes must match; ambiguous or missing copies are reported rather than selected automatically. Matching copies show destination name availability and supported existing networks. This is read-only, not full preflight or remote restore execution, and returns no environment values. Use the destination WebUI to finish recovery. Update both agents. Use trusted LAN connections: peer authentication does not encrypt HTTP traffic. Archive transfer and centralized execution remain future work.

### Existing backup transfer (remote restore stage 2)

A missing remote copy can be transferred from the Restore Manager after trusted LAN approval. The original verified archive remains unchanged, and its origin, backup ID, group ID and timestamp are preserved. The receiver uses the existing rsync staging and checksum publication protocol with an explicit existing-copy reservation. Only verified single-member groups with group metadata are supported; multi-container dependency groups are rejected. Destination conflicts are not overwritten. Live progress and operation history are available. This is archive copying only, not remote container recreation. HTTP/rsync transfer is not encrypted. Update both agents.

### Centralized destination planning (stage 3)

After remote discovery verifies a matching backup, choose Configure remote restoration and explicitly approve trusted LAN configuration review. The same inline manager uses the destination agent's actual network, container, storage and port inventory and existing restore planning functions. Remote backup identity is rechecked for each request; the receiver selects the archive path. Environment values are unmasked and may cross the LAN in unencrypted HTTP. Only options and read-only plan routes are enabled. Remote validation does not reserve resources, grant approvals, or execute a restore. Complete and revalidate restoration in the destination WebUI. Update both agents.

### Centralized remote execution (stage 4 preview)

Remote execution is restricted to standalone new-container recovery into unused storage. Existing container, group, replacement and destructive cleanup operations still require the destination WebUI. The destination rechecks archive identity, reviewed configuration, permissions, source fencing confirmation and unused storage before execution and again during worker preflight. A peer-scoped request UUID and payload digest are persisted with the job before the worker starts; repeating an identical request returns the original job. Status is polled from the destination, and ambiguous starts must be checked there rather than resubmitted. Existing rollback and stopped-container protections remain. Browser request IDs require HTTPS or localhost. Both agents must be updated; unencrypted peer HTTP requires a trusted LAN. Live testing required.

### Unified restore destination workflow (HTTP LAN)

Restore opens with an explicit destination selector, not an already active local plan. Remote discovery runs automatically; missing archives require trusted LAN consent and explicit transfer, followed by automatic verification and configuration. A destination change discards the previous draft and approvals. Only the selected destination can be validated or started, and action buttons name that server. Remote request UUIDs use browser cryptographic getRandomValues, which works on normal HTTP LAN origins; HTTPS is not required. Signed peer HTTP and rsync remain unencrypted: use a trusted isolated LAN. Remote execution remains limited to new standalone containers with unused storage. Destination operation history remains authoritative; persistent centralized history is not yet implemented.

### Transfer feedback and independent group members

Existing archive transfer now accepts independent containers from multi-member backups, but rejects shared network providers/dependents and Compose-managed containers. Receiver retains original manifest identity and publishes a single-member group record; a later copy sharing that group timestamp is rejected rather than overwriting metadata. Full group transfer remains pending. Transfer requests create a queued job before expensive verification. The manager shows immediate submission state, live percent, transferred bytes, average speed, estimated transfer-only time, verification phase and expandable logs; successful transfer automatically rechecks and opens destination configuration. Failed or ambiguous requests require checking history before retry. Persistent job history is available locally; automatic wizard resumption after refresh is not yet implemented. HTTP and rsync remain supported.

### Disaster recovery without original server pairing

A verified archive may be restored even if its original server is offline, removed or unpaired. Archive origin remains unchanged and cross-server fencing approvals, destination identity, checksums, image validation and rollback protections remain in force. Actual communicating agents still require pairing for remote HTTP/rsync operations. Only restore trusted archives; checksums detect corruption, not malicious replacement of an entire archive and its manifest. Configuration preview failures display the reason and a retry control.

### Development scope

Persistent centralized operation history, complete multi-container backup transfer, remote group restoration, and notifications/operation hooks are excluded from the planned development scope. Existing local operation records and local group functionality remain unchanged. Standalone remote recovery and independent archive transfers remain supported. No HTTPS requirement is introduced.

### Limited Docker Compose compatibility

Stopped single-container Compose projects without declared service dependencies or shared container network namespaces can now be backed up using the ordinary archive engine. Suspend external orchestration first. Data-only recovery requires an already deployed, stopped service with matching Compose project, service, configuration hash, exact image and supported storage mappings. Use the destination WebUI for restore; centralized remote execution and archive-copy support for Compose remain excluded. The manager never generates Compose YAML, reads project files, restores `.env` files separately, or recreates Compose-managed containers; keep original Compose definitions and environment files separately. Multi-service projects and group restoration are outside this implementation. Existing standalone workflows and HTTP/rsync remain unchanged. Live testing required.

### Individual backup deletion

The blanket restriction on deleting members of a multi-container backup has been removed. Manual deletion and existing retention can remove individual versions, update group metadata, and leave other archives untouched. Deleting a required network provider can make remaining consumers impossible to restore as a group; surviving dependency references are retained so recovery fails safely. Explicitly pinned backups, incomplete operations, archive identity/integrity and filesystem safety checks remain protected. A failed metadata update restores the selected archive path; an interrupted filesystem cleanup may leave a hidden `.deleting-*` directory for manual inspection. No remote copies are deleted.

### Nested bind mappings in migration

Matching parent/child bind directories with identical relative source and destination paths are transferred as one outer directory, while every original Docker mount remains in the recreated definition and template. Destination snapshot and rollback cover the outer directory once. Parent storage policy controls the entire tree; conflicting child policy, unrelated overlapping paths, symlinked paths, physical filesystem submounts and ambiguous Unraid share/disk aliases remain blocked. Source and destination bind path types are checked before final sync and creation. Both agents must be updated. This change is for migration only; nested backup restore still rejects overlapping destinations until archive consistency validation is implemented. Keep an independent backup and test with non-production data first.
