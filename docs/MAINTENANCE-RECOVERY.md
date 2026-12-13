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

## Interrupted signed updates

Stop future timer launches, let any active worker finish, and preserve a private VM or disk snapshot. Inspect `/var/lib/urf-config-supervisor/approved-update/attempt.json` locally. Before stopping services, the updater records the exact backup name and inventory checksum and binds both the previous and intended software receipts to the attempted Git revisions. If the attempt stopped before this checkpoint, only the previously enrolled receipt can be accepted. Do not delete or replace this journal, reset approval history, or guess the backup based on timestamp.

For a managed nginx install, use the managed recovery guidance above. On an enrolled Lighttpd install, keep Lighttpd, the supervisor, INI, certificates, and routing in place; do not apply the wizard procedure. Before recording recovery, verify the reflector is healthy and the dashboard and `/ws` connection work. Get assistance if files are mixed, operator data changed, or the exact prepared backup or receipt cannot be established.

With the installed revision independently inspected, use the [`reconcile` command](APPROVED-UPDATES.md#stop-updates-or-investigate-a-failure). The worker checks that revision's exact receipt against the attempt and validates the backup when a checkpoint exists. It does not copy files, restart services, or retry the failed candidate. Keep the private evidence if the command refuses.

## Interrupted Lighttpd first install

Do not use the wizard's manifest restoration steps on a Lighttpd installation. Stop future updater launches, let any active updater finish, and preserve a private VM or disk snapshot. Do not remove the update journal, reset approval history, create a manifest, or reinstall the web server to bypass a refusal.

Inspect `/var/lib/urf-config-supervisor/approved-update/bootstrap.json` locally for the exact candidate, approval, and backup identity. If the journal names a backup, the updater will validate that specific backup and its SHA-256 inventory, not the newest directory. Check that the reflector and Lighttpd are healthy and that `/urf/` and the `/ws` connection still work. If the files or live state are mixed, unknown, or unhealthy, stop and get assistance restoring a verified snapshot or exact backup before proceeding. Do not publish the journal or private backup.

When inspection establishes that the prior software is back, use `--outcome restored`; if the exact candidate is healthy and its new receipt exists, use `--outcome installed` instead. Replace the values with those recorded in the journal:

```sh
sudo /usr/bin/python3 -I -B /usr/local/lib/urfd-ng/approved_updates.py recover-lighttpd \
  --candidate ATTEMPTED_COMMIT_SHA --approval ATTEMPTED_APPROVAL_OID \
  --outcome restored --confirm 'INSPECTED LIGHTTPD'
```

This command verifies the selected outcome; it does not restore files or restart a service. `restored` leaves the host unenrolled without assigning the old software a Git revision. `installed` records the verified candidate and enrolls manual mode without enabling the timer. Both keep the approval floor and retire the attempted commit. A refusal retains the journal and backup for investigation.
