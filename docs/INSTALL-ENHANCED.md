# URFD-NG Enhanced — installation, update and removal (private beta)

Scope: a **fresh, dedicated** Ubuntu Server 24.04 x86-64 host. Never run the
installer, updater or uninstaller on an existing reflector, a shared web server
or a host you cannot rebuild. Tested build profile: 1 vCPU / 1 GiB RAM /
~2.5 GiB swap / 25 GB disk, single `make` job (earlier 11F build: 6 min 33 s,
~663 MiB peak RSS). That is a build profile, not a capacity guarantee;
transcoding and sustained traffic are not benchmarked.

## 1. Prerequisites

```sh
sudo apt update
sudo apt install -y build-essential nlohmann-json3-dev libcurl4-gnutls-dev libopus-dev \
  libssl-dev libwebsockets-dev pkg-config python3 iproute2 nginx time
sudo apt install -y certbot          # only for --https
sudo systemctl disable --now nginx   # the installer runs its own nginx instance
free -h                              # add swap first if RAM+swap < ~3 GiB
```

Keep public HTTP blocked while the default nginx package is installed.
`/usr/local` and its `bin`, `sbin`, `etc`, `share` subdirectories must be owned
by root and not group/world-writable (stock Ubuntu already is). Maintenance
refuses to operate otherwise.

## 2. Install

| Goal | Command |
|---|---|
| Preview only (no root, nothing installed) | `./setup.sh` |
| Private install (loopback radio + dashboard) | `sudo ./setup.sh --install` |
| + public HTTPS dashboard | `sudo ./setup.sh --install --https` |
| + public radio listeners | `sudo ./setup.sh --install --public-radio` |
| Both | `sudo ./setup.sh --install --https --public-radio` |

Prompts, in order: reflector identity (`URF` + 3 letters/digits); module
letters written literally (`ABC`, or all 26 letters, no `A-Z` shorthand);
comma-separated protocols (`M17,YSF,MMDVM`, …); P25/NXDN reflector IDs if those
protocols are chosen; for `--https` the DNS hostname and certificate e-mail;
for `--public-radio` the host's public IPv4 address. Confirm with
`INSTALL ON FRESH VM`. Use only identifiers you are authorized to operate.

The installer builds in a private temporary directory, validates the generated
INI with the native validator, installs three hardened systemd services
(`urfd-ng`, `urf-review-web`, `urf-config-supervisor`), waits for an
authenticated health check and the dashboard, then records a root-private
install manifest. On failure it removes the new software and units and keeps
the private configuration for diagnosis (purge it before retrying, §6).
No transcoder, directory registration (calling home) or external bridges are
configured.

### HTTPS (`--https`)
Before running: DNS A record pointing at the host; cloud firewall allows TCP 80
and 443; certbot installed. Issuance uses the webroot method; HTTP redirects to
HTTPS; a certificate-scoped deploy hook reloads the dashboard after renewal; the
system `certbot.timer` is enabled. Confirming installation accepts the Let's
Encrypt subscriber agreement (https://letsencrypt.org/repository/).

### Public radio (`--public-radio`)
Radio listeners bind `0.0.0.0`; only the selected protocols listen. Open only
the UDP ports the wizard prints (defaults: M17 17000, YSF 42000, MMDVM 62030,
DCS 30051, DExtra 30001, DPlus 20001, DMRPlus 8880, URF 10017, P25 41000,
NXDN 41400). The installer never edits firewalls. MMDVM requires per-hotspot
credentials (dashboard → MMDVM users) and DMR IDs present in the DMR ID
database before hotspots can log in. Other protocols accept public clients;
apply your access policy (whitelist/blacklist) as appropriate. IPv6 is not
supported by the health monitor in this beta.

**Never expose** TCP 10101 (admin API), 10102 (internal WebSocket) or 8080
(private HTTP). They are bound to loopback by design.

## 3. Access the dashboard

Private: `ssh -N -L 8080:127.0.0.1:8080 USER@SERVER`, then open
`http://127.0.0.1:8080/?show=admin`. HTTPS installs: `https://HOST/?show=admin`.
The generated admin password is in root-private `/usr/local/etc/urfd-ng/urfd.ini`
(`[Admin]` section). Read it on the server with
`sudo grep -A4 '^\[Admin\]' /usr/local/etc/urfd-ng/urfd.ini`; never paste it
into chats, tickets or logs.

## 4. Update

```sh
cd NEW-RELEASE-SOURCE          # a trusted, reviewed copy of the new release
./update.sh                    # preview
sudo ./update.sh --apply       # type: UPDATE REVIEW VM
```
The updater checks manifest hashes/modes, service units and health; builds a
candidate; validates the existing INI; takes a private backup; stops services;
replaces only binaries, supervisor code and dashboard files; restarts and
re-checks health. On a caught failure it restores the previous software and
restarts (verified natively with an injected non-starting binary).
Configuration, credentials, health policy, systemd units and nginx settings are
not changed, so unit hardening added in later releases applies to fresh
installs only. Updates refuse while a draft, activation marker, queued request
or recovery journal exists; discard or finish those first. Power loss during an
update is not recovered automatically: restore files from the printed
`/var/lib/urf-config-supervisor/maintenance-backup-*` directory.

## 5. Uninstall (keeps your data)

```sh
./uninstall.sh                 # preview
sudo ./uninstall.sh --apply    # type: UNINSTALL REVIEW VM
```
Stops and disables the three services and removes only manifest-owned files.
Keeps `/usr/local/etc/urfd-ng` (INI, credentials, backups),
`/var/lib/urf-config-supervisor`, empty dashboard directories, certificates and
all packages.

## 6. Full removal / reinstall

A fresh install refuses retained paths. After uninstalling, and after copying
anything you want to keep (for example
`sudo cp -a /usr/local/etc/urfd-ng /root/urfd-ng-keep`):

```sh
sudo rm -rf /usr/local/etc/urfd-ng /var/lib/urf-config-supervisor /usr/local/share/urfd-ng
# HTTPS installs only:
sudo certbot delete --cert-name HOST
sudo rm -rf /var/www/urf-review-acme
```
Then run `sudo ./setup.sh --install` again. Packages are left for you to remove.

## 7. Configuration changes from the dashboard

* Existing module permissions (`ProtocolsX`) and MMDVM dynamic timeout:
  Validate, then **Save & Apply live** (reload without restart; verified
  natively: removing M17 from a module refuses new M17 links, restoring it
  accepts them). A reload may interrupt traffic on affected modules.
* Adding/removing modules and changing the M17 port require a controlled
  restart. Dashboard restart activation is off by default; the operator enables
  it with `sudo urf-config-supervisor activation enable` (see
  `docs/MODULE-MANAGEMENT.md`). Updates and uninstall refuse while it is enabled.
* Direct manual INI edits bypass the transaction lock. Stop
  `urf-config-supervisor` first, back up the INI, and validate with
  `sudo urfd-inicheck -q /usr/local/etc/urfd-ng/urfd.ini` before restarting.

## 8. Troubleshooting

```sh
systemctl status urfd-ng urf-review-web urf-config-supervisor
sudo cat /var/lib/urf-config-supervisor/health.json     # monitor result; no secrets
sudo journalctl -u urfd-ng -n 100 --no-pager
sudo ss -lntup | grep -E 'urfd|nginx'
```
Before sharing any output, remove passwords, tokens, hotspot credentials and
addresses you consider private.
