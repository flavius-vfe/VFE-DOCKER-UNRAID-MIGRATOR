# Install version 0.0.2 using Unraid Docker Web UI

## Prerequisite

The repository owner must first publish image `ghcr.io/flavius-vfe/vfe-docker-unraid-migrator:0.0.2` and set its GHCR package visibility to **public**. Until that image exists, Unraid cannot pull it.

## Recommended — install using the single GitHub XML template

Repeat on **both** Unraid servers:

1. Download [my-vfe-docker-unraid-migrator.xml](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.2/templates/my-vfe-docker-unraid-migrator.xml) from GitHub. Before release, the [development copy](templates/my-vfe-docker-unraid-migrator.xml) can be inspected but its image tag is not guaranteed to exist.
2. Using Unraid's File Manager, browse to the boot device (Flash), then `config/plugins/dockerMan/templates-user/`. Upload the XML as `my-vfe-docker-unraid-migrator.xml`. If that filename already exists, preserve a private backup of the installed template and use the upgrade instructions instead of overwriting saved settings.
3. Open **Docker → Add Container**. In the Template selector, choose **vfe-docker-unraid-migrator** under User templates. The filename begins with Unraid's conventional `my-` prefix; the actual Docker container name does not.
4. Enter a different strong **Web Password** on each server. Verify the Docker socket, /mnt, Docker volume, user template and appdata paths, plus Web/Transfer ports 8210/8211. Host networking and the restart policy are preconfigured. Do not add separate Docker port mappings with host networking.
5. Click **Apply**. Unraid downloads the entire prebuilt image from GHCR and starts the container. No source code, Dockerfile, archive, shell command or separate install script is required.
6. Open `http://YOUR-UNRAID-IP:8210`, configure the server LAN IPs and pair both agents. Restrict both ports to a trusted network.

The sole file you upload is the XML template. The repository's `<Repository>` points at the public versioned GHCR image; `<TemplateURL>` points at the immutable release-tagged XML in GitHub. Do not enter a GitHub source-code URL as a Docker image. Unraid versions differ in whether arbitrary remote template URLs can be imported directly; the local upload method avoids that dependency.

## Publishing the first image (repository owner)

1. After reviewing and testing the development pull request, merge the approved release changes into `main`.
2. In GitHub Actions, allow workflows to run; create and push tag **`v0.0.2`**. The `Publish Docker image` workflow builds and pushes image `:0.0.2` automatically. Manual workflow dispatch validates the build but deliberately does **not** publish.
3. In GitHub **Packages**, make the GHCR package **public** so Unraid pulls anonymously. Check that `:0.0.2` is visible before installation.

## Uninstall / protect data

Removing this application container should **not** automatically remove the mapped host `/mnt/user/appdata/vfe-docker-unraid-migrator`. That directory contains private pairing secrets and session data: back it up securely or delete manually when no longer needed. Avoid sharing Docker logs containing host paths and network details.

## Upgrade from 0.0.1

Finish or recover all existing jobs before upgrading either server. Back up the agent appdata, stop both agents, change the image to `:0.0.2`, and start both agents. Do not mix protocol 6 and protocol 7 agents. Existing completed 0.0.1 jobs have no protocol-7 destination journal; do not use their old rollback button. Resolve them manually with verified backups and both container states checked.

The source and replaced destination containers may remain installed with Docker restart policy disabled. Disable Unraid's independent autostart for these containers before migrating; never start them manually while the migrated instance is active. See RECOVERY.md.
