# Native installation — private beta

Use a fresh, disposable Ubuntu Server 24.04 x86-64 VM. Budget test target: 1 vCPU, 1 GiB RAM, 25 GB disk, approximately 2.5 GiB total swap. This is a tested initial build profile, not a guaranteed runtime capacity. Local transcoding and sustained traffic have not been benchmarked.

## Prerequisites

```sh
sudo apt update
sudo apt install -y build-essential nlohmann-json3-dev libcurl4-gnutls-dev libopus-dev libssl-dev libwebsockets-dev pkg-config python3 iproute2 nginx time
sudo systemctl disable --now nginx
```

Keep public HTTP blocked while installing the default nginx package. Do not run on a shared web host or existing reflector. Check available RAM and swap with `free -h`; provision extra swap if needed. The build uses one make job. OpenDHT and optional SQL backends are disabled in this review.

## Wizard

`./setup.sh` previews configuration without installing. `sudo ./setup.sh --install` installs a private instance. Answer callsign as `URF` plus three letters/digits, modules as literal letters (e.g. `ABC` or `ABCDEFGHIJKLMNOPQRSTUVWXYZ`), and protocols as a comma-separated list. Supply valid P25/NXDN IDs if selected. Confirm with `INSTALL ON FRESH VM`. Use your own authorized identifiers for public operation.

To access the private dashboard: `ssh -N -L 8080:127.0.0.1:8080 USER@SERVER`, then open `http://127.0.0.1:8080/?show=admin`. Generated credentials are in the root-private `/usr/local/etc/urfd-ng/urfd.ini`; inspect them locally, never post them or copy them into logs.

## Optional exposure

For HTTPS install `certbot` first, point a DNS A record at the host, allow TCP 80 and 443, and run `sudo ./setup.sh --install --https`. The wizard requests hostname and certificate contact email. It provisions webroot validation, redirect, TLS, renewal hook and the private listener. Automated issuance, HTTPS redirect, renewal dry-run and a manually invoked renewal hook succeeded on the disposable beta VPS; actual scheduled renewal was not observed. Do not expose admin TCP 10101, internal WebSocket TCP 10102 or private HTTP 8080 to the internet. Keep SSH access restricted.

Add `--public-radio` only if public radio service is intended. Provide the actual public IPv4 address, and open only the selected UDP ports shown by the wizard. The installer does not modify firewalls. Configure MMDVM hotspot authentication before use. Directory registration, external bridges and transcoding are not automatically configured. External YSF routing and DMR authentication were demonstrated; detailed M17/DMR audio and IPv6 evidence remain incomplete. The default ID databases are empty: before MMDVM authentication, populate the configured DMR ID file with verified mappings in `id;callsign;name` format (name optional). The file-mode lookup checks changes every ten seconds; use operator-authorized data and keep it out of Git.

## Maintenance

`./update.sh` and `./uninstall.sh` preview operations. `sudo ./update.sh --apply` and `sudo ./uninstall.sh --apply` require a matching install manifest and explicit typed confirmation. Updates preserve credentials and operator configuration, and attempt rollback if a caught failure occurs. Uninstall retains configuration, state and backups. Both interrupt the installed service. Do not use these on existing upstream installations. Native installation, update, uninstall and failed-update rollback passed CI run #13. No automatic power-loss recovery is promised; see [manual recovery](MAINTENANCE-RECOVERY.md). Restart activation is disabled by default and can be explicitly authorized using [operator activation controls](MODULE-MANAGEMENT.md). Disable authorization and discard unwanted drafts before maintenance.

**Reflector Maintenance → Restart URFD-NG** disconnects users and restarts the native service with the saved INI. It does not apply a staged draft or replace the [supervised activation workflow](MODULE-MANAGEMENT.md). The dashboard connection can close before the restart reply arrives; wait for it to reconnect, then sign in again and verify service health rather than retrying immediately.

For public deployment acceptance, use the [consolidated test checklist](PUBLIC-ACCEPTANCE.md).