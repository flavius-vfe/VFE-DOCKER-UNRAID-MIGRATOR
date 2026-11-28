# Manager installation and naming transition

Stable maintenance release 0.0.4 (publication must succeed before installation). Migration Edition 0.0.2 and Manager 0.0.3 remain unchanged.

Fresh installation: use [my-vfe-docker-unraid-manager.xml](https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/refs/tags/v0.0.4/templates/my-vfe-docker-unraid-manager.xml). Container name `vfe-docker-unraid-manager`, appdata `/mnt/user/appdata/vfe-docker-unraid-manager`, WebUI 8230 and rsync 8231. Upload XML to /boot/config/plugins/dockerMan/templates-user/ and select in Docker > Add Container. Supply a unique password. Pair matching versions only, on trusted LAN HTTP/rsync.

Existing installations: the safest upgrade is to keep the existing container name and /data mapping, change only the repository tag to 0.0.4 and Apply after finishing all active operations and resolving recovery-required jobs. Back up agent appdata first; upgrade communicating peers together. The old names remain protected.

Optional clean rename, one server at a time, with all participating agents stopped: finish jobs, resolve recovery records, save the current Unraid XML/configuration and make an independent backup. Stop the old container and disable its autostart. Verify the new appdata directory does not exist. Copy (do not move) the entire old appdata directory to the new path, preserving numeric ownership, permissions, ACLs, xattrs, hardlinks and hidden files, e.g. from Unraid terminal:

```sh
old=/mnt/user/appdata/vfe-docker-unraid-migrator-v003-beta
new=/mnt/user/appdata/vfe-docker-unraid-manager
test -d "$old" && test ! -e "$new" && mkdir "$new" && rsync -aHAX --numeric-ids -- "$old/" "$new/"
```

If any command fails, stop and investigate; do not start the new container. Verify the copy with `rsync -aHAXnci --numeric-ids --delete -- "$old/" "$new/"` (dry run only; investigate any differences). Install the clean template using the copied /data and the original environment/password/ports and all other custom settings. Do not start both containers or pair the copied identity as a new server. Check server identity, settings, pairings, schedules, history and archive discovery before enabling operations. Backup archives outside agent appdata remain in place. If validation fails, stop the new instance and restore the original configuration; never run both with the same identity. Keep the original directory as an offline backup. Do not revert to stale copied state after running new jobs without reconciliation.

No automatic appdata move is performed. The procedure has not been tested on your live hosts. Stop the other product edition before any operation; locks are not shared across editions.
