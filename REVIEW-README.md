# URFD-NG Enhanced — private distribution review (Phase 11B)

**Historical development log.** The warnings and pending tests below describe earlier snapshots, not the current private beta. For current installation use [the enhanced installation guide](docs/INSTALL-ENHANCED.md); for verified results and the maintainer's closeout decision see [acceptance](docs/ACCEPTANCE.md). Do not use this as an upgrade to an existing reflector.

Based on local upstream commit `aa556acfe7cfa51705761d8f24e14a3d52ca16ac` and enhanced deployed source. Upstream GPL version 3 texts are retained in `source/LICENSE` and `source/tcd/LICENSE`; file-level notices remain. Review bundled third-party code and licenses before release.

## Changes
- Full A–Z module lifecycle code is retained, including validated membership checksums and runtime permission verification. Enhanced dashboard is now the sole dashboard under `source/dashboard`. Removed operator-specific external navigation and promotional banner, and its dedicated styles. No replacement external link by default. Custom branding configuration is a future installer feature.
- Removed references to omitted binary favicon/font assets; uses SVG favicon and CSS fallback fonts until exact upstream assets are restored.
- Removed machine-specific preparation code and hashes from the transaction engine. Retained transaction and recovery implementation. Native health model reads configured IPv4 addresses/ports and requires explicit local policy for transcoder sessions and bridge names. No site-specific network or mandatory external bridge is shipped.
- Review monitor and backend gate prohibit restart activation; the draft editor and transaction code remain for subsequent testing. No activation marker or health policy is shipped. No systemd service was installed or started.
- Standard native target paths are `/usr/local/etc/urfd-ng/urfd.ini`, `/usr/local/bin/urfd-ng`, `/usr/local/bin/urfd-inicheck`, `/var/lib/urf-config-supervisor`; the future installer must align all units and paths. The old upstream Docker installer is preserved as `source/setup.sh.upstream-reference`; `source/setup.sh` deliberately exits. Upstream docs and Docker references are not installation instructions for this snapshot.

## Before beta release
Restore clean configuration templates, static assets and needed build/install support from the exact upstream Git revision. Review example passwords, public protocol defaults (including the AmComm creation default), credential handling and licensing. Build an independent native wizard with no password logging, unique credentials, loopback-only administration, safe HTTPS access, and optional transcoder/bridge configuration. Complete live health checks including per-module transcoder state, bridge synchronization, IPv6/additional protocols where supported, stale policy handling, and independent systemd/browser/rollback testing. The current monitor's socket/session/API checks do not prove end-to-end voice operation. No release until fresh-host testing and full secret audit pass.

## Phase 11C addition
The development-only configuration generator and seven test cases are in `installer/` and `tests/`. See `installer/README.md`. Native parser validation and fresh-host testing remain pending.

## Phase 11D addition — experimental native wizard

Run `./setup.sh` for a private preview (no root, no installation). It prompts for reflector identity, module letters, protocols and applicable numeric IDs, then asks whether to generate a private configuration directory. The new root entry point is distinct from the disabled upstream Docker installer in `source/setup.sh`.

The optional `./setup.sh --install` path is **experimental, not yet runtime tested**, for a disposable, fresh Ubuntu VM only. Do not use on an existing reflector, a shared web server, or production. It checks for existing installation paths and services, requires an explicit typed confirmation, builds in a private temporary directory, validates the INI with the native validator, installs private configuration and separate systemd units, and waits for the monitor and HTTP dashboard. On failure it attempts to stop and remove the new service components and retains private configuration/state for diagnosis. This is not yet a general-purpose uninstall or update tool. Do not retry over retained files.

Initial test scope is deliberately loopback-only (including radio protocols). No public HTTPS, firewall changes, external directory registration, bridge configuration, transcoder setup, or restart activation. Access the dashboard through SSH forwarding: `ssh -L 8080:127.0.0.1:8080 USER@SERVER`. The admin password is generated uniquely and stored in the private INI, not logged by the wizard. The wizard requires preinstalled build and nginx dependencies; it does not run apt or alter the system-wide nginx configuration. Ubuntu package installation may start default nginx, so use a disposable VM with no public exposure. The package list printed by the wizard is for review, not an automatic installation. Existing `installer/configure.py` can generate optional transcoder configurations, but device installation and remote pairing are not included in the wizard. Health-policy generation now supplies the explicit empty bridge requirement expected by the monitor.

Local checks: `python3 tests/test_configure.py` and `python3 tests/test_wizard.py`. Native compilation, native validation, actual systemd install, proxy authentication, and rollback of a failed installation need fresh-VM verification. Do not publish this development snapshot.

## Phase 11E — native maintenance tools (experimental)

`./update.sh` and `./uninstall.sh` default to read-only previews (no root required). Their `--apply` paths are intended **only for a disposable Ubuntu VM installed with this Phase 11E or compatible later review wizard**, not an existing upstream or production reflector. The wizard records a root-private install manifest after successful installation. Older review installs without that manifest are intentionally refused. Do not manufacture a manifest for an existing host.

Update checks the manifest, file hashes, root ownership, file modes and service identity, compiles a candidate in a private temporary tree, validates the operator INI and takes a private backup. It acquires the shared transaction lock and refuses any saved draft, activation marker, queued request or recovery journal. It stops the installed services, atomically replaces only the binaries, dashboard files and supervisor code, restarts and checks monitor/API-derived health and HTTP dashboard. The INI, credentials, health policy and service/nginx settings are not overwritten. If a caught failure occurs it attempts to restore the previous software and start the services again. A forced kill, power loss, failed rollback, or package layout change is not covered by automatic recovery; the private backup remains for manual recovery. This initial updater accepts only identical managed file layouts, does not fetch releases or authenticate remote packages, and is not an unattended updater. Use only a trusted locally reviewed source package. Direct shell edits are not protected by the cooperative lock.

Uninstall checks the same manifest and service baseline, takes a private backup, disables/stops only the three native wizard services and removes only manifest-owned software files. It retains the entire configuration and state directories, backups, credentials, other files and system packages. Destructive data purging is intentionally not implemented. A subsequent fresh install will refuse retained paths; migration/reinstallation procedures are not yet provided. A caught failure attempts software and service restoration. Neither maintenance operation enables restart activation. Update and uninstall interrupt service when applied.

Local test commands: `python3 tests/test_configure.py`, `python3 tests/test_wizard.py`, `python3 tests/test_maintenance.py`. The eight maintenance tests use disposable files and mocked service/health calls, not actual systemd or native binaries. They require root in a disposable environment for ownership checks; non-root runs skip them. Native installation, update, failure recovery and uninstall must be validated on a fresh VM before release. Do not run `--apply` on the production reflector. No GitHub publishing yet.

## Phase 11F.2 — budget VPS test candidate

Fresh Ubuntu 24.04 x86-64 test target: 1 vCPU, approximately 1 GiB RAM, 2.5 GiB total swap. Both installation and update builds use one make job, a longer compilation timeout and GNU time resource reporting. Input prompts are unchanged. Install the printed dependencies (including `time`) before invoking `./setup.sh --install`. Keep default nginx stopped/disabled; the wizard runs its own loopback-only nginx instance. Do not use on production. Real build and runtime verification remain pending; this is not an established minimum specification.

## Phase 11F.6 — optional HTTPS (development)

Use `./setup.sh --https` for a non-installing preview. For a fresh Ubuntu VM only,
install the existing prerequisites plus `certbot` and use `./setup.sh --install --https`.
The existing reflector/module/protocol prompts retain their original format. The
additional prompts request a DNS hostname and certificate email. Confirming installation
authorizes the Let's Encrypt terms; review them at https://letsencrypt.org/repository/ first.
The hostname must resolve to the VM, and inbound TCP 80 and 443 must be permitted.
The installer does not modify firewalls. The initial public HTTP listener serves only
ACME challenges, then the installer obtains a certificate using webroot, enables HTTPS,
redirects HTTP to HTTPS and retains the private SSH tunnel listener. It verifies TLS using
normal certificate validation and installs a certificate-specific renewal hook and timer.
Radio listeners, admin TCP and internal WebSocket remain loopback-only; no public radio
service, transcoding or restart activation is enabled by this option. No plain HTTP admin.
The new automated HTTPS flow has not yet been run on a fresh VM. Local tests cover
configuration generation, preview, command construction and renewal-hook scoping only.
Maintenance includes the HTTPS hook in its manifest for installations created with it;
certificates, ACME data and the shared Certbot timer are retained on uninstall or failure.
Manual changes to managed files may cause maintenance to refuse safely. Existing Phase 11F
installations are not migrated automatically. Private preview files must never be committed.

## Phase 11G.1 — public radio review candidate

Optional `./setup.sh --public-radio` generates a private preview. On a fresh disposable
Ubuntu VPS, `sudo ./setup.sh --install --https --public-radio` additionally asks for an
operator-supplied globally routable IPv4 address and binds radio UDP listeners to
0.0.0.0. HTTPS and radio exposure are independent options. Keep TCP 10101/10102 private;
permit only selected UDP protocol ports in the cloud firewall, and TCP 80/443 for HTTPS.
The wizard does not modify firewall rules. MMDVM authentication remains required;
configure individual hotspot credentials before connecting. Other protocols may accept
public connections; apply operator access policies as appropriate. No directory
registration, external bridges or transcoding are configured automatically. Public radio
reachability and actual voice traffic are not yet tested. The health monitor now rejects
unexpected reflector TCP listeners; tests use simulated socket listings, not native
network traffic. Restart activation remains disabled. Never use this review installer
on an existing production server. No GitHub publishing yet.

Run `python3 -m unittest discover -s tests -v` for the 31 local tests. Native public
radio startup, external clients, activation recovery and security review remain pending.

## Phase 11G.2 — generalized transaction supervisor (review)

The runner can dispatch the shared-lock transaction engine using the installation's
health policy, including socket ownership and authenticated module membership and
protocol checks. Recovery takes precedence over new requests. The default installer
still creates no activation marker, and the C++ request bridge remains disabled.
The runner requires both a root-private valid marker and an explicit policy opt-in;
these are for future isolated native testing only. Do not manually arm this build.
Only M17 port and module membership changes are implemented by the engine.
Unknown health topology is rejected; IPv6 and additional protocol health checks
are not yet supported. Unexpected or rejected queues remain fail-closed for manual
review. Maintenance continues to refuse armed or pending transactions.

Run `python3 -m unittest discover -s tests -v` for 39 tests (root-only file ownership
tests require a disposable root environment). Eight new tests exercise the runner
with temporary private files and injected service operations: default monitor,
unarmed queue, policy gate, successful activation, rollback, interrupted recovery,
module membership checksum and invalid marker. Native systemd, live authenticated
health checks and actual radio traffic require independent testing. No production
configuration or credentials are included. Not a release or production upgrade.
