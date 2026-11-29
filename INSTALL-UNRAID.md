# Development installation

Use [my-vfe-docker-unraid-manager-dev.xml](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/heads/development/v0.0.5/templates/my-vfe-docker-unraid-manager-dev.xml) only after the development publishing workflow succeeds. Upload to /boot/config/plugins/dockerMan/templates-user/ and select vfe-docker-unraid-manager-dev in Docker > Add Container. Configure a unique password. Keep the default dedicated /data mapping, HTTP 8240 and rsync 8241. Never reuse stable agent appdata or production backup roots. Stop stable and other development agents on participating servers before testing. Use matching updated development agents and disposable workloads.

For updates, finish or recover all active jobs, back up development appdata and Force Update each development container. The tag 0.0.5-beta.1 is reused for development. No stable image is changed.

For rollback to stable, finish or resolve development operations, stop the development container, and resume the unchanged stable installation using its original image and appdata. Do not reuse development state in stable. No automatic copying or migration of appdata occurs.

Development uses the Docker socket and host storage with write access. Separate ports and appdata are not a security sandbox. Use a dedicated test host where possible; restrict HTTP and rsync to trusted LAN. Never expose them publicly.
