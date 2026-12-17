# Upgrade an existing Lighttpd reflector

**Review build: do not run this on a live reflector until the one-time upgrade has passed the project’s disposable Ubuntu acceptance checks and the maintainer has published an upgrade bundle.** This is for the supported Enhanced native Lighttpd layout, not a fresh installation or a universal installer for custom or upstream reflectors.

## What the one-time upgrade does

After authenticating the maintainer's release archive and extracting it into a root-owned directory, open the extracted `urfd-ng-upgrade` directory in an administrator terminal and run the one-time command:

```sh
/usr/bin/python3 -I -B upgrade-existing.py
```

The bundle identifies one exact signed release. The upgrade checks the existing services and configuration before asking you to type `UPDATE`. If you cancel, it does not install anything, change the configuration, or restart a service. After you confirm, it installs the trusted updater, verifies the maintainer’s approval, and prepares the existing configuration supervisor for monitor-only use if it supports that transition. Drafts cannot restart the reflector in monitor-only mode.

The signed installer builds and validates the selected software before it restarts the reflector. **The restart disconnects users**, so wait until the reflector is idle. This does not reinstall Lighttpd or replace the INI, SSL certificates, site routing, or extra dashboard files. It does not follow `main` or run a downloaded shell script.

## After the first upgrade

Refresh the dashboard and sign in again. Future updates are in **Admin → Maintenance → Signed software update**. The timer checks for maintainer-approved releases; **it does not install them unless you approve the restart in Admin**. No Git or Linux commands are needed for those routine updates.

If preflight refuses the installation, keep the message and ask the project maintainer. Do not delete drafts, markers, policy files, or recovery journals to force an update. If preparation succeeded but the software install failed, the supervisor may already be in monitor-only mode. The timer is only enabled after the exact new installation has been verified. If the installer says the release is installed but it could not verify the timer, do not repeat the first installation; report the timer issue separately.

## Release and support limits

- Only use an intact bundle received through the maintainer’s authenticated release instructions. The bundle contains trusted privileged helpers, the public publisher key, and the exact release commit and signed tag object to confirm. The bundle’s own integrity is established before running it; the publisher signature checked by the worker separately authenticates the reflector software it installs.
- The first upgrade deliberately refuses unsupported supervisor versions or occupied paths it cannot verify. A running `urf-config-supervisor.service` alone does not establish compatibility. It also needs the existing HTTPS virtual host from `[Names] DashboardUrl` to answer locally at `/urf/` and `/ws`. This cannot verify public DNS, access from another network, or browser sign-in. The existing managed nginx procedure remains [separate](APPROVED-UPDATES.md#enroll-a-managed-nginx-installation), and this flow does not convert nginx, Docker, or arbitrary service layouts.
- Before any live rollout, exercise the complete bundle with the same legacy systemd and Lighttpd layout on a disposable Ubuntu host. Verify real restart and dashboard login, preserved web service and operator files, manual-mode status, and refusal or recovery behavior after a failed step. Source checks and scratch fixtures alone do not qualify a live host.
