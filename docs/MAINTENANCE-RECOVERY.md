# Interrupted maintenance recovery

## Managed nginx installation

The native update test verifies automatic rollback after a caught health-check failure. Abrupt host loss, SIGKILL, filesystem failure and power loss are not automatically recovered by the maintenance tool. Use this guidance only for an installation made by the enhanced native wizard.

1. Preserve the VM/disk and take a private snapshot before making changes. Do not rerun installation, update or uninstall to force past a manifest error.
2. Restrict public access. Inspect the three service states, journal and transaction markers locally. Never publish INI contents, private backups or credentials.
3. If an activation request or activation transaction journal exists, do not delete it or perform maintenance restoration. The activation supervisor has its own recovery procedure; obtain assistance if it cannot complete.
4. For interrupted software maintenance, stop the managed services before restoring files. Identify the correct maintenance-backup-* directory under /var/lib/urf-config-supervisor. Check its ownership, permissions, timestamp and backed-up install-manifest.json. Verify every backed-up managed file against its recorded SHA-256 before selecting it. If the backup is incomplete or ambiguous, stop and obtain assistance.
5. Restore only the managed software and original manifest from one verified backup, preserving the recorded file modes and root ownership. Do not automatically overwrite the current operator INI, health policy, credentials, activation history or certificates. If operator data changed, investigate separately. Do not restore to arbitrary paths from an untrusted manifest.
6. Reload systemd, validate the configuration with the restored native validator without printing private output, and verify nginx configuration. Start the reflector, web service and supervisor only after validation succeeds. Verify service health, authenticated dashboard access, listeners, original manifest and configuration integrity before reopening public access.

Use a matching trusted source checkout for verification. Never edit the manifest just to suppress a mismatch. Keep the private rollback backup until recovery has been independently confirmed. These manual steps are guidance, not an automated or runtime-verified power-loss recovery procedure.

## Retired signed Admin updater

The signed Admin software updater has been removed from URFD-NG Enhanced. Hosts that previously opted in may still have its timer and files installed. They are not used by the dashboard any more and can be disabled locally:

```sh
sudo systemctl disable --now urf-approved-update.timer urf-approved-update.service
sudo rm -f /etc/systemd/system/urf-approved-update.timer /etc/systemd/system/urf-approved-update.service
sudo systemctl daemon-reload
```

Keep `/var/lib/urf-config-supervisor/approved-update/` if you are investigating a past attempt; otherwise it may be archived privately. Update software from a trusted checkout with `./update.sh` instead.
