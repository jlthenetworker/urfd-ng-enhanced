# Native installation — private beta

Use a fresh, disposable Ubuntu Server 24.04 x86-64 VM. Budget test target: 1 vCPU, 1 GiB RAM, 25 GB disk, approximately 2.5 GiB total swap. This is a tested initial build profile, not a guaranteed runtime capacity. Local transcoding and sustained traffic have not been benchmarked.

## Prerequisites

Use a booted Ubuntu Server VM with Python 3 and working APT repositories. After you confirm, setup installs missing build and runtime packages (including `make` and nginx) before building the reflector. It suppresses automatic startup of the stock nginx service when installing nginx and uses its own dashboard service instead. If nginx is missing and the VM already has a custom `/usr/sbin/policy-rc.d`, setup stops without replacing that policy. Packages stay installed if a later setup step fails. Previewing sample files or cancelling does not install packages.

Do not run on a shared web host or existing reflector. If nginx was preinstalled, leave its stock service disabled. Check available RAM and swap with `free -h`; provision extra swap if needed. The build uses one make job. OpenDHT and optional SQL backends are disabled in this review.

## Wizard

From an unrecorded terminal in the repository root, run `./setup.sh` without `sudo` and choose private installation, public HTTPS only, public radio only, or both. The menu also lets you save sample files or exit. For interactive installations, choose and confirm your web Admin password before setup requests `sudo`. If you're logged in directly as root, the password prompt comes after `INSTALL ON FRESH VM`. Neither entry is displayed. Use a unique passphrase or password manager: 15–128 printable ASCII characters, no `#` or `;`, and no spaces at either end. This is separate from the Linux account password used by `sudo`. No installation begins until you review the summary and confirm it.

Answer callsign as `URF` plus three letters/digits, modules as literal letters (e.g. `ABC` or `ABCDEFGHIJKLMNOPQRSTUVWXYZ`), and protocols as a comma-separated list. Supply valid P25/NXDN IDs if selected. Use your own authorized identifiers for public operation. For scripts that pipe the answers into setup, use `sudo ./setup.sh --install` and the `--https` or `--public-radio` flags as needed. Do not prepend `sudo` when entering answers in a terminal. With piped input and no flags the script still only offers to save sample files.

To access the private dashboard: `ssh -N -L 8080:127.0.0.1:8080 USER@SERVER`, then open `http://127.0.0.1:8080/?show=admin`. Sign in as `admin` with the password you chose. Installs with piped input still generate a random password without an extra prompt. The password is stored in the root-private `/usr/local/etc/urfd-ng/urfd.ini`; never post it or copy it into logs.

### Choose whether to enable signed software updates

During a fresh interactive install, `./setup.sh` asks **Enable signed software updates from Admin? [no]**. Press Enter to leave the updater off, or answer `yes` to set it up. No command-line switches are needed.

To opt in, run `./setup.sh` as your normal user from a trusted, clean Git checkout, with no switches. Setup handles elevation when needed. Answer **yes** when asked **Enable signed software updates from Admin?** Setup uses the bundled publisher public key and verifies it against the pinned fingerprint; you do not need to supply a key file or fingerprint. If setup cannot verify enrollment, it will not treat the updater as ready.

Setup reads the installer revision from that checkout before it installs anything, so the checkout must be a Git clone, not a copied folder. A clone owned by your login account works, and so does a root-administered clone (for example one made with `sudo git clone` under `/opt`) when the checkout and every parent directory are root-owned and not group- or world-writable. If setup stops because the folder is not a Git clone, is owned by a different ordinary account, or sits under a writable parent, clone the repository again as your normal user in your home folder and rerun `./setup.sh` from there, or answer `no` to signed updates. Setup does not override Git's ownership check.

Opting in enrolls the updater in manual mode and starts its timer, which schedules checks for signed updates. It does not install updates automatically. After the host reports a successful check, use **Admin → Maintenance → Signed software update** to review and approve an available update. If you leave updates off, that panel will report that software updates are unavailable.

### What's included on a fresh install

Run `./setup.sh` from a current Enhanced checkout on a fresh VM. It builds the reflector from that checkout and installs the matching dashboard in one pass; there is no second update to run afterward. Admin includes outbound MMDVM client editing, native **URF Peer Links**, and the reflector configuration **Save changes** workflow, including live names for existing modules.

Those tools are included in every install mode. That does not enable or provision external connections: outbound MMDVM stays disabled until configured, and URF peering still needs URF enabled on the relevant modules and a reciprocal peer setup. An older checkout installs its own version, not the latest GitHub commit. The wizard is for fresh installations and will not overwrite an existing reflector.

## Optional exposure

For HTTPS, point a DNS A record at the host, allow TCP 80 and 443, and choose a menu option that includes **Public HTTPS dashboard** (or pass `--install --https` in a script). After you confirm installation, setup uses the system's configured APT repositories to install `certbot` if missing. It reuses the standard APT executable and refuses to install a second copy if it detects a Snap, manual, or unusable Certbot installation. Preview and non-HTTPS modes do not install it. The wizard requests hostname and certificate contact email. It provisions webroot validation, redirect, TLS, renewal hook and the private listener. Automated issuance, HTTPS redirect, renewal dry-run and a manually invoked renewal hook succeeded on the disposable beta VPS; actual scheduled renewal was not observed. Do not expose admin TCP 10101, internal WebSocket TCP 10102 or private HTTP 8080 to the internet. Keep SSH access restricted.

Choose a menu option with **public radio** only if public radio service is intended (or pass `--install --public-radio` in a script). Provide the actual public IPv4 address, and open only the selected UDP ports shown by the wizard. The installer does not modify firewalls. Directory registration, external bridges and transcoding are not automatically configured. External YSF routing and DMR authentication were demonstrated; detailed M17/DMR audio and IPv6 evidence remain incomplete.

### Incoming DMR hotspots

When MMDVM is selected, new installs do not require individual hotspot passwords. The administrator password, access lists and outbound bridge credentials are unchanged. Hotspots still need a DMR ID the reflector can resolve; this lookup is not proof of identity. Fresh installs with MMDVM or DMRPlus configure the reflector to fetch the RadioID directory over HTTPS at startup and refresh it daily. The reflector caches the download in `dmrid.dat.cache` and also reads local entries from `dmrid.dat`. The installer does not download the directory or create hotspot accounts. Check the reflector journal for a successful load before opening the DMR port. For an offline deployment, use a local bulk ID file in `Mode = file`; see [ID databases](../source/docs/CONFIGURATION.md#id-databases). Use `--require-hotspot-passwords` for a password-required deployment.

Fresh installations with module D configured write `AutoLinkModule = D` for YSF, P25, NXDN, and MMDVM without enabling any listeners. Without D, YSF, P25, and NXDN get no explicit default; enabled MMDVM still defaults to the first module entered. In the wizard or with `--mmdvm-default-module`, choose another configured module or `none` to override MMDVM’s default. See the [MMDVM server reference](../source/docs/CONFIGURATION.md#mmdvm-server) for TG and slot rules.

Updates do not rewrite existing INIs. In Admin → Reflector configuration, enter a single configured module letter in `AutoLinkModule` and save these edits separately from other settings. Saving an autolink for an omitted `[P25]`, `[NXDN]`, or `[MMDVM]` section creates that section with `Enable = false`; it does not enable the listener. Admin cannot create an omitted `[YSF]` section because it requires frequency settings. Admin validates and backs up the INI without reloading or restarting the service. Restart the reflector during a maintenance window to apply the change. If Admin says the INI was replaced but crash durability is uncertain, refresh the saved settings and check the INI and backup before retrying or restarting. To remove an explicit setting, remove the INI line manually, validate the file, and restart.

## Maintenance

`./update.sh` and `./uninstall.sh` preview operations. `sudo ./update.sh --apply` and `sudo ./uninstall.sh --apply` require a matching install manifest and explicit typed confirmation. Updates preserve credentials and operator configuration, and attempt rollback if a caught failure occurs. Uninstall retains configuration, state and backups. Both interrupt the installed service. Do not use these on existing upstream installations. Native installation, update, uninstall and failed-update rollback passed CI run #13. No automatic power-loss recovery is promised; see [manual recovery](MAINTENANCE-RECOVERY.md). Restart activation is disabled by default and can be explicitly authorized using [operator activation controls](MODULE-MANAGEMENT.md). Disable authorization and discard unwanted drafts before maintenance.

**Reflector Maintenance → Restart URFD-NG** disconnects users and restarts the native service with the saved INI. It does not apply a staged draft or replace the [supervised activation workflow](MODULE-MANAGEMENT.md). The dashboard connection can close before the restart reply arrives; wait for it to reconnect, then sign in again and verify service health rather than retrying immediately.

For public deployment acceptance, use the [consolidated test checklist](PUBLIC-ACCEPTANCE.md).