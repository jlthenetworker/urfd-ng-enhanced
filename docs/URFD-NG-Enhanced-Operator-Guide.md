# URFD-NG Enhanced: Installation and Configuration Guide

Set up the reflector, configure the Admin portal, and run a native installation on Ubuntu Server 24.04. Use this guide for a fresh native installation, not for upgrading an existing reflector or migrating from upstream URFD, XLX, or Docker.

Use the guide from the same branch, tag, or release bundle as your installer; setup behavior can differ across revisions.

## Start here

- **First install:** [Plan the host and ports](#1-plan-the-host-and-ports) → [Install the reflector](#2-install-the-reflector) → [Sign in and verify](#3-sign-in-and-verify) → [Set up the first radio path](#4-set-up-the-first-radio-path).
- **Configuration:** [Use every section of the Admin portal](#5-use-the-admin-portal) → [Apply changes and manage modules](#6-apply-configuration-changes) → [Configure features outside the portal](#7-configure-features-outside-the-portal).
- **Transcoding:** [Decide whether you need it](#81-when-you-need-transcoding) → [Choose AMBE devices or plugins](#82-choose-the-vocoders) → [Set up one server](#84-local-setup-reflector-and-tcd-on-one-server) or [two servers](#85-remote-setup-reflector-and-tcd-on-separate-servers).
- **Operations:** [Back up update and recover](#9-back-up-update-and-recover) → [Troubleshoot](#10-troubleshoot).

A **module** is a lettered room on the reflector. A **protocol** is the language a radio client or network uses to connect. A **mapping** tells the reflector which module a particular talkgroup, DG-ID, or external link uses. **Transcoding** converts audio between incompatible codecs. A listener, a permitted module, a mapping, and a transcoder connection are separate things. Getting one right does not imply the others are working.

## 1. Plan the host and ports

Use a **dedicated, fresh Ubuntu Server 24.04 x86-64 VM** with systemd, administrator access, and outbound package access. A previously verified installation built and started on 1 vCPU, about 1 GiB RAM, 25 GB disk and about 2.5 GiB total swap; treat that as a build reference, not a traffic or transcoding capacity estimate. Check `free -h` and `df -h /` first. Do not install over a shared nginx server or an existing reflector. Keep an independent SSH session or provider console available while changing firewalls.

Before installing, write down your authorized reflector identity (`URF` plus three letters or digits), the module letters you need, and one initial protocol. Start with **module A and M17** if you only want to bring up a private instance. If you have a radio or hotspot only for another supported protocol, select that protocol instead. Choose uppercase module letters, not ranges: `ABC`, not `A-C`. Decide who may see the dashboard and who may connect by radio before opening either service.

| Service | Port / transport | Where it belongs |
| --- | --- | --- |
| Private dashboard | 8080/TCP | Loopback; reach through SSH. |
| Internal Admin and dashboard WebSocket | 10101 and 10102/TCP | Loopback only. Do not forward them publicly. |
| Optional public web | 80 and 443/TCP | Choose an installation type with public HTTPS. Port 80 serves certificate-validation requests and redirects other public requests to HTTPS. |
| Optional TCD | 10100/TCP in this guide | Same host on loopback, or an explicitly restricted private network. Not an internet listener. |
| Radio protocols | Selected UDP ports below | Local to the server unless you choose public radio. Open only the UDP ports for protocols you enabled. |

| Wizard protocol | Default UDP port | Typical client |
| --- | ---: | --- |
| `M17` | 17000 | M17 client or hotspot |
| `YSF` | 42000 | System Fusion hotspot or gateway |
| `MMDVM` | 62030 | Incoming DMR HomeBrew hotspot/repeater |
| `DExtra` | 30001 | XRF-style D-Star client |
| `DPlus` | 20001 | REF-style D-Star client |
| `DCS` | 30051 | DCS-style D-Star client |
| `DMRPlus` | 8880 | DMR+ client; not the HomeBrew/MMDVM listener |
| `URF` | 10017 | URF reflector peer; requires peer configuration |
| `P25` | 41000 | P25 hotspot; provide the assigned reflector ID |
| `NXDN` | 41400 | NXDN hotspot; provide the assigned reflector ID |

HTTPS and public radio are **independent choices**. HTTPS protects browser traffic, not radio or TCD traffic. For public radio you need a globally routable IPv4 address. Behind NAT, forward only the required UDP ports to the VM; also check the provider and host firewalls. The wizard does not edit any firewall. A DNS name does not open a port or register your reflector in a directory. Do not assume that a public web page makes the radio service reachable.

## 2. Install the reflector

### 2.1 Get the release source and prepare the VM

Use the release checkout or source bundle supplied by the maintainer. If cloning the [URFD-NG Enhanced repository](https://github.com/jlthenetworker/urfd-ng-enhanced), use your existing Git authentication as your normal user. Check out the designated release revision and record it with `git rev-parse --short HEAD`. Run the commands below from the **top-level directory**, where `setup.sh` sits next to `installer/` and `source/`. Do not use the upstream `source/setup.sh`, `source/docker/` or `source/reflector/build.sh` as substitutes.

On a fresh Ubuntu Server VM with Python 3 and working APT access, `./setup.sh` installs missing build and runtime packages after you confirm. It prevents the stock nginx service from starting when it installs nginx. If you preinstalled nginx, leave the stock service disabled. Cancelling setup or saving sample files does not install packages.

For **2. Public HTTPS dashboard only** or **4. Public HTTPS dashboard and public radio**, setup installs `certbot` from the server's configured APT repositories if it is missing. This happens only after you confirm installation and requires working APT access. Setup reuses the standard APT installation and stops if it detects an incompatible Certbot installation, rather than adding a second copy. Private and public-radio-only installs and sample-only runs do not install Certbot. If another setup step fails later, the OS package stays installed.

For public HTTPS, point the public DNS **A** record at this host and make TCP 80 and 443 reachable before certificate validation. Do not publish a stale AAAA record. Have a certificate contact email ready. The enhanced installer uses its own nginx service; do not re-enable Ubuntu's default nginx service for this setup.

### 2.2 Install with the exposure you chose

From a terminal on the fresh VM, run the installer with no options:

```sh
./setup.sh
```

Choose **one** installation type:

| Menu choice | What becomes reachable |
| --- | --- |
| **1. Private install** | Dashboard through SSH; radio on the reflector server only. |
| **2. Public HTTPS dashboard only** | Public HTTPS dashboard; radio stays local to the server. |
| **3. Public radio only** | Public IPv4 radio; dashboard stays private. |
| **4. Public HTTPS dashboard and public radio** | Both services are reachable when their firewall and DNS prerequisites are met. |
| **5. See the setup questions or save sample files** | Nothing is installed or made reachable. |
| **0. Exit without changes** | Nothing is installed or written. Pressing Enter at the menu also exits. |

Only choices **1–4** can ask for administrator access. If `sudo` prompts for a password, use your server account password, not your reflector Admin password.

Enter your authorized reflector callsign, the module letters you want (for example `ABC`), and a comma-separated list of protocols (for example `M17,YSF,MMDVM`). If you select P25 or NXDN, enter the assigned reflector ID when prompted. For public HTTPS, enter the hostname and certificate contact email; for public radio, enter the public IPv4 address, not `0.0.0.0` or the VM's private address. The wizard shows a summary before it installs. Type **`INSTALL ON FRESH VM`** only if the summary is correct. Compilation uses one make job and can take several minutes. The installer leaves TCD, external bridges, and directory registration unconfigured. Native builds disable DHT and optional SQL credential backends. For automation, explicit flags remain available; run `./setup.sh --help` to see them.

Run `./setup.sh` from an unrecorded terminal without putting `sudo` in front of the command. The wizard asks you to choose and confirm your web Admin password before it requests administrator access, so the password does not pass through `sudo` terminal input. If you're logged in directly as root, the password prompt comes after `INSTALL ON FRESH VM`. The wizard hides both entries and will not install if they do not match. Use a unique password or passphrase of 15–128 printable ASCII characters. Avoid `#`, `;`, and spaces at either end so the configuration readers preserve the password exactly. Save it in your password manager. Installs with piped input still generate a random password without prompting.

If the installer reports existing managed files, units, or occupied ports, stop and investigate. If an install fails after starting, private configuration or certificate state can remain. Do not delete files or rerun the install to force it through; use the [recovery guidance](MAINTENANCE-RECOVERY.md) or return to a clean VM snapshot when appropriate.

### 2.3 Optional: see the setup questions or save sample configuration files

**Skip this if you're ready to install.** The wizard already asks you to review your choices before you confirm. If you want to see the questions without installing, choose **5. See the setup questions or save sample files**. This does not ask for administrator access.

The wizard asks for a callsign, module letters and protocols, then shows your choices. For a practice run you can enter `URF123`, `A` and `M17`; `URF123` is an example, not a public allocation. When it asks **`Create private preview files?`**, answer **`no`** to exit without saving anything. Answer **`yes`** only if you want to inspect sample configuration files: the wizard writes them to a new local folder called `private-install-preview`. It does not compile or install the reflector, start services, or check that your radio or dashboard can be reached.

The sample files are **not** used by the installer. To install, run `./setup.sh` again, choose an install type (1–4), and enter your actual settings. Choose your Admin password during installation; the sample password is only for the preview. Keep any sample files private and out of Git.

## 3. Sign in and verify

1. On the VM, check the three services and confirm that the local web server answers:

   ```sh
   systemctl is-active urfd-ng.service urf-review-web.service urf-config-supervisor.service
   curl --fail --silent --show-error --output /dev/null http://127.0.0.1:8080/
   ```

   If a service is not `active`, diagnose it before continuing. If `curl` is unavailable, use a browser over the tunnel below. Check the listening addresses with `sudo ss -lntup`; compare them with [the port plan](#1-plan-the-host-and-ports).

2. From your own computer, open an SSH tunnel for the private dashboard. Replace `USER@SERVER` with your actual login and host. If 8080 is already in use locally, use 18080 on the left side of the `-L` argument and in your browser URL.

   ```sh
   ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 USER@SERVER
   ```

   Open `http://127.0.0.1:8080/?show=admin`. With public HTTPS, use `https://YOUR-HOSTNAME/?show=admin` instead and verify that browser TLS is trusted. The SSH tunnel forwards **web TCP only**; it does not forward UDP radio traffic.

3. Sign in as `admin` with the password you chose during setup. If you installed with piped input, find the generated `[Admin]` password in the root-private `/usr/local/etc/urfd-ng/urfd.ini` using a local privileged editor or viewer. Do not paste the INI into chat, attach it to a support ticket, or expose it with a web server. Credentials for hotspots, external networks and TCD are separate. Sign out on a shared computer.

4. Verify the reflector callsign, expected module letters, and at least one current Dashboard/Admin refresh. A working page with stale or empty live data can indicate a broken `/ws` connection. Use the configured origin, not a different hostname or a second proxy that strips WebSocket upgrade headers. An expired session or a reflector restart can require signing in again. After a timeout from a button that changes state, refresh the relevant list and check the saved/running state before trying again.

The main dashboard is a **status** page, not the operator console. On an exposed dashboard, unauthenticated visitors may see operational information such as callsigns, links or last-heard activity. Hiding IP addresses is not the same as making that page private. Use the SSH-only arrangement if this information must stay private.

## 4. Set up the first radio path

Test **one protocol at a time**, on a module that permits it. Use a client on the VM for the default loopback-only radio listeners; an external hotspot cannot reach them over the web SSH tunnel. For authorized external testing, use the public-radio configuration with narrow UDP firewall rules. A hotspot profile must use the **radio listener's host and port**, not the web URL.

### M17 or YSF

- **M17:** Point the client at the reflector address and UDP 17000 unless changed. Select an existing module that allows M17. Confirm link, receive, and transmit using a second authorized compatible client; an empty last-heard list is normal until there has been traffic.
- **YSF:** Point the hotspot/gateway at UDP 42000 unless changed. The generated `[YSF]` enables DG-ID; use Wires-X room selection or the DG-ID for the target module. With the standard letter mapping, `10` selects A, `11` B and `12` C. Confirm traffic lands on the intended module and test return audio. The **YSF links** section is for outbound links and does not set the incoming hotspot's room.

### Incoming DMR hotspot (MMDVM server)

**For a public reflector, users do not need individual hotspot accounts.** Select `MMDVM` during installation and allow it on every module you want DMR users to reach. Fresh installs with MMDVM do not require hotspot passwords by default. When asked for a startup module, press Enter to use D if configured, otherwise the first module you entered (`ZA` defaults to Z). You can choose another configured module or type `none` to start unlinked. The initial link uses TS2, usually TG9. If TG9 is already mapped to another module, the reflector tries the module's own talkgroup or its XLX module number; if neither routes back to the intended module, the hotspot starts unlinked. Hotspot operators can still change modules themselves.

Fresh installs with MMDVM or DMRPlus configure the reflector to fetch the RadioID directory automatically. The installer creates an initially empty `dmrid.dat` for local entries; the reflector saves the downloaded directory as `dmrid.dat.cache`. Existing INIs are not changed by updates. To enable the same directory lookup on an existing install, use the [host-side procedure](#7-configure-features-outside-the-portal) to edit its `[DMR ID DB]` section without replacing the whole INI:

```ini
[DMR ID DB]
Mode = both
URL = https://radioid.net/static/user.csv
RefreshMin = 1440
FilePath = /usr/local/etc/urfd-ng/dmrid.dat
```

1. **Check that the shared DMR ID directory loaded.** The reflector downloads it at startup and refreshes it daily. Check the reflector journal for a successful load and a nonzero database size before accepting connections. If your server cannot fetch a directory, use `Mode = file` with a current bulk ID file in `id;callsign;name` format (name optional). A hotspot still needs an ID the reflector can resolve to a callsign. An ID match is not proof of identity; public mode does not verify the hotspot password. The web Admin login, access lists and outbound bridge credentials are separate and are not disabled by this setting.
2. **Give operators the radio endpoint and module selection instructions.** Point the hotspot at the reflector's hostname or IP and MMDVM UDP port (default 62030), using its own registered DMR ID. No reflector account or reflector-issued password is needed. With an XLX-style hotspot profile, select the module in the client: the standard private link commands are `4001` for A through `4026` for Z, with voice on TG9 on the hotspot side of the reflector link. The hotspot may translate TG9 to a different radio-side TG. Alternatively, publish shared group TG/slot mappings, for example `TG123 = A,TS2` in `[MMDVM]`. These mappings apply to everyone; don't create one per user. An explicit mapping can override a legacy module number, so keep the documented selection and the saved map in sync.
3. **Verify with a hotspot not listed under MMDVM users.** Check that it appears in **MMDVM nodes**, can select the intended modules, and can pass two-way DMR audio. The hotspot always connects as DMR; a module can also carry other enabled protocols, but cross-codec audio requires suitable TCD coverage. A disabled protocol or a module closed to DMR remains unavailable to the hotspot.

**Existing installations:** Updating the software does not rewrite your INI. In Admin → Reflector configuration, set `AutoLinkModule` to a single configured module letter under YSF, P25, NXDN, or MMDVM. Save autolinks separately from other settings. If `[P25]`, `[NXDN]`, or `[MMDVM]` is missing, saving its autolink adds that section with `Enable = false`. Admin will not create a missing `[YSF]` section because it requires receive and transmit frequency settings.

Admin validates and backs up the INI without reloading or restarting the service. Admin Reload and SIGHUP refuse a configuration with pending listener autolink changes; restart during a maintenance window to apply them. If Admin reports that the INI was replaced but crash durability is uncertain, refresh the saved settings and check the INI and backup before retrying or restarting. To remove an explicit autolink, remove the line from the INI, validate the file, and restart.

Avoid editing the INI by hand while Admin is saving it. Admin and the activation supervisor share a transaction lock, but editors that ignore it can still race the save between its final check and the atomic replacement.

Set MMDVM `RequireAuth = false` only if you intend to admit hotspots without passwords. For scripted fresh installs, `--mmdvm-default-module B` selects B, `--mmdvm-default-module none` starts unlinked, and `--require-hotspot-passwords` opts into passwords.

Without TCD, keep the initial test to a compatible codec family. Enabling M17 and DMR on A does **not** make M17 and DMR users hear each other.

## 5. Use the Admin portal

Use the section links after signing in. Some sections, buttons, or rows appear only if the corresponding protocol, connector, credential backend or plugin is active. A missing connector is not an authentication failure. Use **Refresh** in the relevant section after changes and read its result message, especially when it says a change was applied in memory but could not be saved.

### 5.1 Talkgroups: temporary outbound mappings

1. Under **Talkgroups**, select the intended **Protocol**: an outbound `MMDVMClient` connection (select the named instance if several are active), or `SvxReflector` for an already configured upstream SvxLink connection. This does not configure incoming MMDVM or SVX node logins.
2. Enter the numeric **Talkgroup**, select the existing local **Module**, and enter the **Timeout in s** (form default: 900 seconds). For MMDVMClient choose **TS1** or **TS2** to match the intended routing. Click **Add talkgroup**.
3. Refresh and check the client, TG, module, slot, mapping type and remaining time. **Remove** removes a dynamic entry; static mappings come from configuration. The first mapping on a module can be primary (TX/RX); secondary MMDVMClient mappings receive only. **Kerchunk**, where shown, sends a short transmission toward the master; use only on a network and TG where you have approval. Depending on connector settings, a BrandMeister API key can manage remote static subscriptions rather than relying on a kerchunk. Do not enable remote synchronization against settings another operator manages.

### 5.2 D-Star links and YSF links: outbound connectors

| Section | Prerequisite | What to enter and verify |
| --- | --- | --- |
| **D-Star links** | Matching `[DCSClient]`, `[DExtraClient]` or `[DPlusClient]` enabled with your authorized callsign | Pick **Protocol**; enter **Host**, **Port** (usual DCS 30051, DExtra 30001, DPlus 20001), **Remote module**, and **Local module**. Use the remote operator's values. **Connect**, refresh, and confirm the intended module becomes connected. DPlus may require gateway registration. **Remove** targets the selected local mapping. |
| **YSF links** | `[YSFClient]` enabled with your authorized callsign | Enter **Host**, **Port** (usually 42000), **Local module** and remote **DG-ID** (0–99; use 0 when not selecting a specific remote group). **Connect**, refresh and verify traffic in both directions. **Remove** detaches the mapping. |

These buttons change running mappings; use verified `[DCSClient]`, `[DExtraClient]`, `[DPlusClient]` or `[YSFClient]` INI mappings for links that must come back at startup. The inbound protocol and similarly named outbound connector are distinct. If the connector is inactive, see [outside-portal settings](#7-configure-features-outside-the-portal). Get the remote operator's permission; verify the direction of routing and avoid parallel paths that relay the same traffic twice.

**Native URF peer links:** In Admin, open **URF Peer Links**. Enter the remote reflector's `URF` callsign, hostname or IP address, and URF UDP port (normally `10017`). Select the shared module letters, then add the peer. URF must already be running and permitted on each selected module. The remote operator must add your callsign, reachable address and port, and the same module letters on their side. This form does not open firewall ports or configure the remote reflector.

**XLX peer links:** Open **Admin → XLX Peer Links** to add, edit or delete a static link to a compatible XLX peer. Fresh Enhanced installs disable `[XLXPeer]`. Before adding or editing a link, enable that listener in `urfd.ini` and include `XLXPeer` in `Protocols<letter>` under `[Modules]` for each shared module. Apply the listener configuration before refreshing the editor. If the installation manages firewall or listener bindings separately, check those with the host operator; saving a link does not change them.

Enter the remote `XLX` callsign (or `DCS` callsign for a peer that speaks XLX, not a native DCS link), host, and shared module letters. The reflector sends XLX requests to its own listener port on the remote host, so both ends must use the same UDP port (normally `10002`; the interlink file accepts `1024–49000`). Ask the other operator to add a reciprocal entry with your reachable address and your XLX peer identity: the `[XLXPeer] Callsign` override, if set, otherwise your reflector callsign with its prefix replaced by `XLX`.

The table shows the saved UDP port separately from the effective dial port, and Edit starts with the effective port. A listener on `49001–65535` can still dial peers, but Admin disables Add and Edit because the interlink file cannot save that port. Canonical, unambiguous rows can still be deleted. The editor writes to the same interlink file as URF without rewriting unrelated rows. Legacy and ambiguous rows are read-only. If someone changed the file while you were editing, refresh and reopen the row before retrying. The live-session column matches by callsign only: saving does not establish a connection, and deleting does not confirm that the peer disconnected.

The dashboard saves the entry to the configured interlink file, normally `/usr/local/etc/urfd-ng/urfd.interlink` on a native install. The running reflector picks up the change automatically. **Refresh** to check progress: saved is not connected. A live session is reported for the callsign, so it may still be using earlier settings if the file was edited while connected. Check two-way audio separately. Use **Edit** on a saved static URF row to change its host, UDP port or modules; the callsign stays fixed. **Delete** removes the saved row after confirmation. This is not a live disconnect control, and neither saving nor deleting confirms that a live session has changed. If the interlink file changed after you selected a row, refresh and review the latest settings before retrying. Rows with duplicate callsigns, legacy callsign or protocol casing, DHT-only entries and other peer protocols must be managed in the [interlink file](../source/docs/CONFIGURATION.md#reflector-interlinking).

Admin serializes add, edit and delete requests within one reflector process. Do not overlap Admin writes with a manual edit, script, file restore, symlink change, or writes from another reflector using the same file. Coordinate a maintenance window with other Admin users, or stop the reflector before editing manually. Admin checks for changes before atomically replacing the file, but the check and replacement are separate: they cannot prevent an independent write in between. Refresh the saved list after manual changes before using Admin again.

### 5.3 SVX users and nodes

**SVX users** manages credentials for local `[SVXServer]` nodes. Enter the node **Callsign** and a unique **Password**, click **Add user**, and configure the matching `CALLSIGN` and `AUTH_KEY` on the node. Use the operator-approved server address/port and selected or monitored TGs. Protocol 2 with `AUTH_KEY` is the supported server path here; certificate-only protocol 3 is not. Use **Remove** to revoke the configured login; afterwards verify the desired result, including whether the client must reconnect.

**SVX nodes** displays connected nodes and their reported connection/TG information. It is not an editor for `[SvxReflector]` upstream settings. A listed node proves connectivity, not that its TG reaches a module. Configure a TG-to-module mapping and TCD for cross-mode SVX audio. Keep the default-disabled advanced services private until separately validated.

### 5.4 MMDVM users and nodes

**MMDVM users** is only for a password-required incoming DMR service (`RequireAuth = true`), not public hotspot access or outbound master passwords. In password-required mode, enter a **Callsign or DMR ID** and a unique **Password**, then select **Add user**. **Remove** deletes the selected credential; verify the result after reconnecting. If the portal reports that only runtime state changed, resolve the persistence issue before relying on the change after a restart. For public access, use the [shared DMR ID directory](#incoming-dmr-hotspot-mmdvm-server) instead of adding users here. Removing a credential does not deny a hotspot when password checks are off.

**MMDVM nodes** shows connected hotspots/repeaters and their slot/module status. Compare the node's reported slot with the TG map and permission on that module. If the table is empty, check listener enablement, UDP/firewall, ID lookup and credentials before changing routing.

### 5.5 Access lists and credential database

- **Whitelist** and **Blacklist** accept a callsign or prefix pattern (for example `DL*`) and an optional note. Use **Add to whitelist** or **Add to blacklist**, review the list and test one allowed and one denied client. The lists are not a replacement for DMR/SVX credentials or interlink authorization. **An empty whitelist or a catch-all rule is not deny-all.** Removing the last restrictive whitelist entry can broaden access; heed the warning and check before confirming. Do not grant access to an entire prefix when only one callsign needs it.
- **Credential database** shows the configured backend, availability and cache information; it does not show or edit users' passwords. Native installs use the INI backend. **Flush cache**, if available, discards cached lookups; it does not delete credentials or change the backend. Refresh to see the latest state. If an edit succeeded only in memory, resolve the backing store or private INI permission/write problem; do not loosen file permissions just to clear an alert.

### 5.6 Transcoder

**Transcoder → Refresh** shows module sessions, connected/disconnected state, transmitting user or idle state, input codec, packet and mismatch counts, and measured round-trip times when available. It does not install TCD, choose the vocoder, or change the gain. With no assigned or connected modules the table can be empty. Configure TCD as described in [section 8](#8-install-and-configure-tcd). Check the selected module during a real test call; an idle TCP connection is not proof of good audio.

### 5.7 DMR Network Manager: persistent outbound bridges

An outgoing `MMDVMClient` connects to a master as a hotspot; it is not the incoming `[MMDVM]` service. A fresh install leaves the outbound client disabled. Only connect to networks that permit this use, with the IDs and credentials issued for it. [BrandMeister's bridging rules](https://help.brandmeister.network/bridges/bridging-to-brandmeister/) do not permit using a hotspot login to bridge a reflector or server. Request an approved link such as OpenBridge through BrandMeister instead.

If no module permits the outbound bridge, go to **Reflector configuration → Refresh saved settings → Modules**. For the intended module only, check **MMDVMClient** alongside its existing protocols, click **Save changes**, and confirm the live reload. Wait for the running settings to be verified, then return to **DMR Network Manager → Refresh bridges** and reopen the editor. Selecting incoming **MMDVM** does not grant this permission. If all permitted modules already have mappings on the other DMR network, review those mappings or permit `MMDVMClient` on a different module.

1. Click **Refresh bridges**; verify the current connectors, networks/masters, IDs, TGs, modules and connection state.
2. Use **Edit** on the default `MMDVMClient` row or another eligible client. Supply the upstream master address and port, network, callsign and authorized hotspot ID. Set the intended talkgroup, local module and timeslot. The connection fields also cover the local UDP port, RX/TX frequencies in Hz, device information, software/firmware labels, fallback ID and protocol blocks. The editor supports one static TG per client; use the private INI for multi-TG mappings or to remove a stored secret. For the **Add client** shortcut, verify any suggested name and ID, and supply an AmComm password when the form requests it.
3. Leave the hotspot security password blank for ordinary edits to keep the stored or inherited value. If a saved password exists and you change the destination, enter the credential issued for the new master. Before moving the primary client, give affected named clients their own master address, port and password. If you need to pin an inherited address or port to the same value, set it explicitly in the private INI: the dashboard only saves changed values. The optional BrandMeister API key is separate from the login password: it can change remote static talkgroup subscriptions. Stored secrets aren't shown. Keep screen sharing off while entering either secret.
4. **Save & Apply**, review the result, and refresh. Changes to connection settings can require a scheduled host restart; the dashboard does not restart for you. **Pause/Resume** affects the running connection, **Enable/Disable** changes the saved setting, and **Reconnect** retries the link. **Delete** removes eligible saved clients. The manager still prevents conflicting module assignments across networks.
5. Confirm the network, ID, authorized TG, module and slot, then check **Connected** and test two-way audio separately. With no transcoder, only an already compatible codec can feed the target network. A failed bridge is not a reason to reuse another operator's ID or password or turn off credentials.

**Adding AmComm:** In **DMR Network Manager → Add client**, choose **AmComm**. Enter the authorized hotspot callsign and DMR ID, the AmComm password issued for that connection, and the talkgroup, local module, and timeslot. The preset uses `3103.amcomm.network:62031` and stores the callsign on the new client. You do not need to configure or enable the default `MMDVMClient` or connect to BrandMeister first. Existing clients are not changed; to give an older AmComm client its own callsign, use **Edit** on that client. A successful save does not confirm upstream login or audio.

**Adding a custom DMR network:** In **DMR Network Manager → Add client**, choose **Custom MMDVM network**. Enter a stable network identifier (for example, `my-dmr-network`), the operator-provided master hostname or IP address and UDP port, the authorized hotspot callsign and DMR ID, and the password issued for that connection. Enter the talkgroup and timeslot from the network operator; the custom form does not provide a talkgroup directory. Use a module that permits outbound MMDVMClient and has no other enabled outbound MMDVM client mapping. New custom clients are saved with `BlockProtocols = MMDVMClient` to prevent direct traffic exchange with other outbound MMDVM clients. Keep that block in place to preserve isolation. The password is stored in the private INI and is not shown again. BrandMeister and AmComm remain available as presets.

Use this option only if the network operator permits the connection and provides compatible MMDVM settings. Saving validates and records the configuration; it does not establish that TGIF or any other external master accepts the connection. Check **Connected** and verify audio separately.

### 5.8 Protocol controls, Maintenance and Log

- **Protocol controls:** Use the matching **Reconnect** button for an active outbound connector. This can interrupt that link; it will not create a missing connector. Under **Blocked protocol pairs**, choose two protocols and click **Block** or **Unblock**. The rule acts in both directions; test both. These are runtime controls; **Back to urfd.ini** reverts them to saved rules. Use `BlockProtocols` in the relevant sections for persistent policy. To allow or deny a protocol on one module, use **Reflector configuration** instead.
- **Maintenance:** **Reload configuration** requests a selective reload; it cannot change everything and may interrupt affected traffic. **Restart URFD-NG** disconnects users and restarts the native service with the saved INI. It does not apply a staged draft; use the supervised activation procedure in section 6 for that. The dashboard may disconnect before it receives a reply. Wait for it to reconnect, sign in again, and check service health before retrying. **Clear last heard list** clears it for all viewers and cannot be undone.
- **Log:** Use **Refresh**, **Search**, and the level buttons to narrow recent messages. Check the host journal for startup or restart failures and older context. Redact passwords, keys, IPs and operator data before sharing evidence.
- **Plugin sections:** When a trusted protocol plugin is installed and advertises Admin forms, those sections have their own **Refresh**, add and remove controls. Follow that plugin's documented fields and permissions. Do not assume widgets or protocols from a different build are included by the enhanced installer. A reflector protocol plugin and a TCD codec plugin are different components.
- **Reflector configuration:** Use the procedures below for saved settings, live edits, drafts, backups and activation.

## 6. Apply configuration changes

**Start with Admin → Reflector configuration → Refresh saved settings.** Edit the settings you need and click **Save changes**. The dashboard validates the edit for you. Read-only data and secrets cannot be edited here.

| Kind of change | What the panel can do |
| --- | --- |
| Display names, protocol permissions of an **existing** module, or `[MMDVM] DynamicTimeout` | **Save changes** saves and applies these without restarting. Module names do not change module letters or routing. The MMDVM timeout is in minutes for incoming hotspots (0 means no expiry). |
| Module membership (`Modules`) or the M17 listening port | **Save changes** saves a draft, not a live change. Use **Advanced → Review / activate draft** only with host authorization. Expect a restart. |
| Other restart-class fields | **Save changes** can save a draft, but the supervisor does **not** activate these fields. Review and apply supported changes manually with the host procedure in section 7. |
| Read-only or unshown fields | Use the correct host-side file and documented feature. The browser does not expose passwords or unrestricted INI editing. |

The restart-class settings include identity and contact/description fields under `[Names]`; protocol enable flags and applicable ports; calling-home and IPv4/IPv6 binds; transcoder port/bind/modules; echo controls; M17 base callsign; MMDVM authentication; YSF auto-link, DG-ID, default frequencies and registration display; P25/NXDN auto-link and ID; USRP and SVX settings; outbound connector enable flags; and lookup mode/refresh interval. Save live and restart-only edits separately. **Advanced** also contains manual validation, drafts, backups and activation status.

### Rename a module

1. Under **Modules**, edit the display name for the existing letter (the `DescriptionA`, `DescriptionB`, etc. fields). Leave the module letters and protocol choices alone.
2. Click **Save changes** and wait for confirmation that the name is running. Open **Modules** to see the new name; an already-open Modules page picks it up on its next status refresh.
3. If a name-only draft already exists and still matches the saved configuration, use **Load draft**, review the values, then click **Save changes**. A draft with restart-only changes is not applied with a name edit.

The native updater refuses to run while a draft exists. If you staged names before updating, write down the module letters and proposed names, discard the draft in the old dashboard, then update. Re-enter the names and use **Save changes** in the new dashboard. Do not move the draft file or bypass the updater check.

### Change which protocols may use a module

1. Under **Modules**, find the module and use its protocol controls to change the allowed list. The listener must also be globally enabled: allowing `YSF` on A will not start a disabled YSF listener. Restrict new permissions to the protocols you intend to test.
2. Click **Save changes** and confirm the live reload. Do not include a membership or listener edit in the same live action. The reload can interrupt affected traffic.
3. Verify running permissions, and test that a permitted path works and a removed path is denied. If the browser reports stale state or that saved and running settings differ, refresh and reconcile; don't keep clicking Apply.

### Add or remove modules, or change the M17 port

1. On the host, schedule downtime and confirm the services are healthy. With **no saved draft or pending transaction**, run the following from the matching source checkout and type **`ENABLE ACTIVATION`**:

   ```sh
   sudo python3 installer/activation_control.py enable --apply
   ```

   This authorizes supported changes; it does not restart the reflector. Do not create marker files by hand.

2. Refresh saved settings. Select or deselect module letters, or edit only the M17 port. Keep at least one module. New membership added by this editor defaults to **M17-only** permissions; change existing module permissions separately after activation. Before removal, move or remove dependent maps, default modules, and TCD assignments. For a port change, reserve the new port and plan firewall and client updates.
3. Click **Save changes** to validate and stage a draft. A normal reload or restart will **not** apply a draft. In **Advanced**, select **Review / activate draft**, read the exact diff and confirm only when ready to restart. The confirmation only queues the work. Expect active users and the browser session to disconnect.
4. Reconnect, sign in, check **Activation status**, refresh saved settings and verify the actual module or listener and service health. A failed or rejected activation may retain its draft. Resolve the reported cause before retrying, and do not edit the INI while the transaction or recovery is pending. For an unsupported edit, do not try to force activation by mixing it with an allowed one.
5. When done, with no pending transaction, disable authorization with `sudo python3 installer/activation_control.py disable --apply` and type **`DISABLE ACTIVATION`**. Discard an unwanted draft before software update or uninstall. **Backup history** lists private backups and offers a redacted preview; it is not a one-click restore or a substitute for offline backups.

## 7. Configure features outside the portal

Use this procedure when a specific setting cannot be committed safely in the portal. Stop if an activation request or recovery is pending. Disarm activation, resolve or discard any draft, schedule an outage, and copy the current INI to protected storage. Select a unique backup path and keep the copy and parent directory accessible only to the root/operator. Do not edit generated systemd files, nginx config, or the installation manifest to make an INI change.

On the VM, use `sudoedit /usr/local/etc/urfd-ng/urfd.ini` (with a trusted local editor). **Change keys in their existing sections**; the examples are not full replacement INIs. Keep private ownership and modes. Validate without dumping values and restart during the window **only after validation succeeds**:

```sh
sudo /usr/local/bin/urfd-inicheck -q /usr/local/etc/urfd-ng/urfd.ini &&
  sudo systemctl restart urfd-ng.service
systemctl is-active urfd-ng.service urf-review-web.service urf-config-supervisor.service
```

Verify the intended listener, module or connector, dashboard health and actual radio traffic. Parser success does not guarantee a port is free, a remote login is accepted, or the supervisor recognizes a custom topology. If the restart fails, check the journal and restore the verified pre-edit INI privately; validate and restart again. If there is a transaction journal, use [maintenance recovery](MAINTENANCE-RECOVERY.md), not an ad hoc file overwrite. For no-outage changes, use the explicitly supported live controls instead.

| Need | Where to configure it and what to verify |
| --- | --- |
| Identify the reflector and label modules | `[Names] Callsign`, `DashboardUrl`, `Sponsor`, `Country`, `SysopEmail`; `[Modules] DescriptionA`, etc. Keep public contact details intentional. Test the rendered dashboard. Changing callsign can affect clients and registrations. |
| Enable a radio listener | Set `Enable` and `Port` in the actual protocol section and `Protocols<letter>` in `[Modules]`. Verify transport, bind, firewall, authorized ID and client routing separately. P25/NXDN use `ReflectorID`; YSF uses DG-ID/Wires-X, optional auto-link and the configured default RX/TX frequencies. |
| Change network exposure | `[IP Addresses] IPv4Binding` is the local bind; `IPv4External` is the advertised address. For the supported public IPv4 path use the wizard at fresh install; a bind change does not install TLS or update firewalls. Validate IPv6, G3 and additional listener configurations separately; the native health checks do not cover those setups. Never move internal management ports onto the public bind. |
| Set IDs, frequencies, access or peers | `[DMR ID DB]`, `[NXDN ID DB]`, `[YSF TX/RX DB]` use private files from the wizard. `[Files]` points to access lists and `urfd.interlink`. Configure peer entries with the peer operator and the correct protocol; an open inbound `URF` port is not a peer map. See [interlinking](../source/docs/CONFIGURATION.md#reflector-interlinking). |
| Map static talkgroups | Put `TG<number> = A,TS2` in the intended MMDVM **server** or **client** section, with the agreed TG, module and slot; or use module `TG<letter>` and the adapter's documented rules. `[SVXServer]` mappings use `TG<number> = A` without a DMR slot. Use separate modules or bidirectional blocks as required to prevent unwanted cross-network audio. |
| Start outbound D-Star or YSF connectors | Enable the exact `[DCSClient]`, `[DExtraClient]`, `[DPlusClient]` or `[YSFClient]` section with your authorized callsign. For persistence add `Map1`, etc. D-Star uses `host,port,remote_module,local_module`; [YSFClient](../source/docs/CONFIGURATION.md#ysf-client-connector) uses `host,port,local_module[,dgid]`. |
| Configure SVX/AllStar, OpenBridge or directories | Use `[SVXServer]` for incoming nodes, `[SvxReflector]` for an upstream SVX login, `[USRP]` for AllStar, `[OpenBridge]` for an agreed DMR peer, or `[CallingHome]` for directory registration. These are separate and default off; the enhanced installer provisions none of them. Stable cross-mode SVX/USRP audio requires an appropriate transcoded module. Review exact keys in the [upstream configuration reference](../source/docs/CONFIGURATION.md). Do not use upstream public-exposure recommendations for the enhanced private interfaces. |
| Change admin access or dashboard privacy | Set `[Admin] User` and `Password` privately. Keep `[Admin]`, `[WebSocket]` and `[Dashboard] Admin` enabled if you need web management. Keep the admin/WS binds on loopback; the nginx listener proxies `/ws`. `[Dashboard] LinksIP` and `PeersIP` default to `HideIP`; public last-heard information is controlled separately from login. Rotate the admin password during a controlled window and test a fresh session. |

**Example: bootstrap one outbound DMR connection** (optional, separately validated). Edit the existing `[MMDVMClient]` section. Replace each uppercase placeholder with authorized values; the literal block below is not deployable. `62031` is an example remote master port, not your incoming MMDVM port. Use the network's required frequencies and `Network` setting. If the master requires distinct RX/TX values, do not copy the same value to both fields.

```ini
[MMDVMClient]
Enable = true
MasterAddress = MASTER_HOST
MasterPort = 62031
DmrId = AUTHORIZED_HOTSPOT_ID
Password = PRIVATE_MASTER_PASSWORD
Callsign = AUTHORIZED_CALLSIGN
RxFreq = RX_HZ
TxFreq = TX_HZ
TG123 = A,TS2
```

Replace `TG123` with the authorized talkgroup key and `A,TS2` with your routing. If you later add instances, use unique authorized hotspot IDs; use the named or numbered INI style consistently. Configure and verify one connection before creating more. See [MMDVMClient](../source/docs/CONFIGURATION.md#mmdvmclient) for master inheritance, primary/secondary TGs, `FallbackDmrId`, and optional BrandMeister API synchronization. An API key can modify remote static subscriptions: do not configure one unless you intend that behavior.

**Example: configure a persistent outbound reflector link.** After testing a link in the portal, choose the matching INI section. Substitute your actual registered callsign and the remote operator's hostname, port and module or DG-ID. These are two independent examples; use only the section you need. The DCS example maps remote B to local A; the YSF example maps local C to remote DG-ID 15.

```ini
[DCSClient]
Enable = true
Callsign = AUTHORIZED_CALLSIGN
Map1 = dcs.example.net,30051,B,A

[YSFClient]
Enable = true
Callsign = AUTHORIZED_CALLSIGN
Map1 = fusion.example.net,42000,C,15
```

For an **incoming SvxLink node** instead, start with `[SVXServer] Enable = true`, `Port = 5300` (TCP and UDP) and an agreed mapping such as `TG123 = A`. Enable the matching protocol on the chosen module and configure TCD for cross-mode routing. Add the node credentials in **SVX users**. On the SvxLink side, set `HOSTS` to the reflector address and port, `CALLSIGN` to the configured node callsign, `AUTH_KEY` to the matching private password, and `DEFAULT_TG` / `MONITOR_TGS` to the agreed TG. Check the node comes online and that its TG maps to A; then verify audio in both directions. To connect *out* to someone else's SVX server, configure `[SvxReflector]` with `Host`, `Port`, `Callsign`, `Password` and a `TG<number>` mapping instead. The two ends are not interchangeable.

## 8. Install and configure TCD

**URFD-NG** handles radio and network connections and routes traffic to modules. **TCD** is the separate service that converts audio for those modules. There is no second transcoder package to install: the reflector's `[Transcoder]` section enables its listener, and the `tcd` program connects to it. The enhanced installer does not install TCD. A local setup and a two-server setup use the same software and codecs; only the placement, addresses and firewall rules change.

### 8.1 When you need transcoding

| What you want to do | Need TCD? |
| --- | --- |
| Connect M17 users to other M17 users, or DMR users to other DMR users | **No**, when the carried voice is already compatible. A DMR bridge does not require TCD just because it connects to another network. |
| Offer M17, DMR and D-Star on separate modules without mixing their audio | **No.** Enabling several listeners or modules does not by itself require TCD. |
| Let M17 and DMR, D-Star and DMR, or M17 and P25 hear one another on the same module | **Yes.** The receiver needs voice in a different codec. Both protocols and the desired routing must still be allowed on that module. |
| Route SvxLink or AllStar/USRP PCM audio to digital voice modules | **Yes.** TCD must serve the module used by the bridge. |

Decide by **audio format**, not just the name of the network. YSF narrow digital voice (DN) and voice-wide (VW) use different codec paths. Having a codec in common also does not guarantee that a particular protocol pair can route voice between them. If all of your paths carry compatible audio, leave `[Transcoder] Port = 0` and skip TCD.

### 8.2 Choose the vocoders

| Mode or family | Vocoder support |
| --- | --- |
| M17 | Built-in Codec2 |
| P25 and YSF VW | Built-in OP25 IMBE |
| D-Star | AMBE, provided by a supported DVSI device or a compatible codec plugin |
| DMR, YSF DN, NXDN | AMBE2+, provided by a supported DVSI device or a compatible codec plugin |

**If you are buying hardware:** TCD uses supported USB serial vocoder devices, not a loose chip or the AMBE chip already inside a radio. Look for a **DV3000-class** device (one channel; e.g. ThumbDV or DVstick-30) or a **DV3003-class** device (three channels; e.g. DVstick-33 or USB-3003). The same model can serve either family; you don't need to buy one special D-Star model and one special DMR model. TCD assigns the channels.

| Hardware-only layout, with fixed channels | Full modules served | What TCD assigns |
| --- | ---: | --- |
| Two DV3000 devices | 1 | One D-Star channel and one DMR-family channel. This is the example below. |
| One DV3000 plus one DV3003 | 2 | TCD splits the channels automatically: two D-Star and two DMR-family channels across the two devices. |
| Two DV3003 devices | 3 | One device supplies D-Star and the other the DMR family. |

A single DV3000 needs a software codec for the other family; a single DV3003 in its normal mode also needs the other family in software. **One DV3003 with the `mixed` suffix is a special case:** with both codec choices on `dvsi`, it can cover one module entirely in hardware. If you assign additional modules, you need compatible plugins for the channels the device cannot cover. See [single-DV3003 mixed mode](../source/tcd/README.md#single-dv3003-in-mixed-mode). Plan for the number of modules you actually assign and check startup assignments before adding more.

**No hardware is necessary if compatible software covers both AMBE families.** However, the bundled Codec2 and OP25 alone are insufficient for this TCD build: it checks both AMBE families at startup even if the only path you intend to use is M17 ↔ P25. Use a trusted, compatible TCD codec plugin for any uncovered family or module. No AMBE plugin binary ships with this project. Verify license obligations, provenance and plugin ABI before use; the service loads the `.so` as executable code.

### 8.3 Install TCD on the server that will run it

Choose the reflector server for a local setup, or a separate server for a remote setup. Any USB vocoders must be visible **on the server running TCD**; if it is virtualized, arrange USB passthrough before configuring it. A remote TCD server does not need the reflector, nginx, the Admin portal or the enhanced installer. Use matching URFD-NG and TCD source revisions and matching architecture/ABI; the TCP transport uses the hosts' packet layout. The following build is for Ubuntu x86-64:

```sh
sudo apt update
sudo apt install -y build-essential libspeexdsp-dev libwebsockets-dev libssl-dev libncurses-dev
make -C source/tcd -j1 all
```

Run `make` as your normal user from the root of the full source checkout. The build uses shared files from `source/reflector/` and produces `source/tcd/tcd` (the audio service) and `source/tcd/tcdmon` (the optional terminal monitor). The checked-in unit is `source/tcd/config/tcd.service`; this checkout does not include a `config/tcd.ini` template. Create the configuration using one of the recipes below. Keep the TCD unit, binary and data separate from those managed by the enhanced reflector installer.

### 8.4 Local setup: reflector and TCD on one server

Connect the USB devices to the reflector server, or install your reviewed plugin there. Choose an existing module (A below) and permit both protocols you want to bridge. Generate a unique, long random secret (hex avoids whitespace or INI comment characters). Replace `SAME_PRIVATE_TCD_SECRET` **in both files** with that value; it is not the web admin password.

**On the reflector: `/usr/local/etc/urfd-ng/urfd.ini`.** Edit the existing section and [validate and restart](#7-configure-features-outside-the-portal) during a maintenance window. `BindingAddress` is an address **on the reflector**. Leaving it on loopback makes the TCD socket unreachable from another machine; no external firewall opening or port forward is needed.

```ini
[Transcoder]
Port = 10100
BindingAddress = 127.0.0.1
Modules = auto
Password = SAME_PRIVATE_TCD_SECRET
```

**On the same server: `/usr/local/etc/tcd.ini`.** Create this as a root-owned file with mode `0600` for the supplied service. On a new TCD installation only, use `sudo install -m 0600 /dev/null /usr/local/etc/tcd.ini` to create the empty file, then `sudoedit /usr/local/etc/tcd.ini`. Do not run the creation command over an existing configuration. This file is **flat**: no `[Transcoder]` heading. This example uses two DV3000s:

```ini
ServerAddress = 127.0.0.1
Port = 10100
Modules = A
Password = SAME_PRIVATE_TCD_SECRET
Monitor = false
CodecDStar = dvsi
CodecDMR = dvsi
DeviceSerial = FIRST_DV3000_SERIAL
DeviceSerial = SECOND_DV3000_SERIAL
```

Replace the serial placeholders with the devices' actual serials, not `/dev/ttyUSB0` or `/dev/ttyUSB1`. Check `/dev/serial/by-id/` on the TCD server. If you need `tcd --list-devices`, stop any running TCD first; on Linux the command can bind the FTDI driver, so run it only where those devices are intended for TCD. Confirm the two assignments in the startup log. Continue to [start and verify](#86-start-tcd-and-verify-the-audio-path), or substitute the software settings below if you are not using two devices.

### 8.5 Remote setup: reflector and TCD on separate servers

Choose this when the reflector is hosted elsewhere and the vocoders are physically attached to your own server, or when you want TCD's CPU load on a different machine. First establish a trusted private connection (for different sites, use an encrypted VPN). In this example the reflector's private IPv4 is `10.66.0.10` and the TCD server's private IPv4 is `10.66.0.20`. Substitute your own assigned addresses.

1. **Reflector server:** permit inbound **TCP 10100** on the private interface only, from `10.66.0.20`; ensure the provider firewall and VPN policy agree. Do not open or forward 10100 over the public internet. Leave the existing radio and web ports alone. Put the reflector's own private address in `/usr/local/etc/urfd-ng/urfd.ini`, then [validate and restart](#7-configure-features-outside-the-portal):

   ```ini
   [Transcoder]
   Port = 10100
   BindingAddress = 10.66.0.10
   Modules = auto
   Password = SAME_PRIVATE_TCD_SECRET
   ```

2. **TCD server:** plug in the vocoders or install the reviewed codec plugin **here**, then build TCD as in [section 8.3](#83-install-tcd-on-the-server-that-will-run-it). Create the private flat `/usr/local/etc/tcd.ini` using the same ownership and permissions as for a local install. Enter the **reflector's** private address in `ServerAddress`, not the TCD server's own address. TCD initiates the TCP connection; it needs outbound access to the reflector on 10100, not an inbound listener or router port forward. The example uses two DV3000s on the TCD server:

   ```ini
   ServerAddress = 10.66.0.10
   Port = 10100
   Modules = A
   Password = SAME_PRIVATE_TCD_SECRET
   Monitor = false
   CodecDStar = dvsi
   CodecDMR = dvsi
   DeviceSerial = FIRST_DV3000_SERIAL
   DeviceSerial = SECOND_DV3000_SERIAL
   ```

3. Check that the private interface and route exist on both hosts before starting the services. On the reflector, `sudo ss -lntp 'sport = :10100'` should show `10.66.0.10:10100`, not a wildcard or public address. If boot-time startup fails because the reflector's private address is not ready, arrange for the private interface/VPN to come up before the reflector service starts. Start and check TCD on the remote host as described below. The shared password authenticates the connection; **it does not encrypt the audio**. Use the VPN even if password authentication works across the open internet.

### 8.6 Start TCD and verify the audio path

**Software or hybrid instead of two DV3000s (either setup):** keep `ServerAddress`, `Port`, `Modules`, `Password` and `Monitor` from your chosen recipe. For software-only, replace the `DeviceSerial`, `CodecDStar` and `CodecDMR` lines with the following. Replace the path with your reviewed installed `.so` and the choice values with the names exported for each codec. They can be the same name if one plugin covers both. If you use two different plugin files, add a `CodecPlugin` line for each.

```ini
DeviceSerial = none
CodecPlugin = /usr/local/lib/tcd/REVIEWED_CODEC_PLUGIN.so
CodecDStar = DSTAR_PLUGIN_NAME
CodecDMR = DMR_PLUGIN_NAME
```

For a hybrid with one DV3000 serving D-Star, configure its serial, keep `CodecDStar = dvsi`, and choose the loaded software plugin for `CodecDMR`. A named software choice bypasses hardware for that family; with `dvsi` and a compatible fallback plugin, TCD can use hardware where assigned and use the plugin for uncovered modules. Leave `CodecP25` and `CodecM17` at their bundled defaults unless you have a reason to change them.

**Start on the machine running TCD.** With the reflector listening, try `sudo ./source/tcd/tcd /usr/local/etc/tcd.ini` from the reviewed source checkout. Check the configured module, vocoder assignments, and connection log. Stop the foreground process with Ctrl-C before starting the service. Do not run two TCD instances for the same devices and active modules. On a new TCD installation, install the already-built binaries and supplied unit:

```sh
sudo install -m 0755 source/tcd/tcd source/tcd/tcdmon /usr/local/bin/
sudo install -m 0644 source/tcd/config/tcd.service /etc/systemd/system/tcd.service
sudo systemctl daemon-reload
sudo systemctl enable --now tcd.service
systemctl is-active tcd.service
```

The supplied unit starts `/usr/local/bin/tcd /usr/local/etc/tcd.ini` and runs as root. Do not give that service an untrusted `.so`, configuration path or source tree. An operator-hardened unprivileged service with private config and narrowly scoped device access is separate work; do not make the INI readable to everyone to simplify access.

1. In the reflector's **Admin → Transcoder**, confirm that module A shows **connected**. With `Modules = auto`, a missing row can mean no TCD has connected for that module. On the reflector, verify the listener address. On the TCD host, check `sudo journalctl -u tcd.service -n 80 --no-pager` for device, plugin, connection or authentication errors. In the remote setup, a timeout points you to routing, firewall or binding first; an authentication rejection points you to the shared secret. A connected socket establishes neither correct radio routing nor working audio.
2. Make a short call between same-codec endpoints first to confirm ordinary routing. Then transmit from M17 and listen on DMR on A, and reverse the direction. Use the protocols you actually plan to support, and confirm intelligible audio both ways, the expected input codec, and no sustained drops or mismatches. Check an untranscoded module still passes compatible audio. Repeat for additional modules you assign. Verify the exact codec pairs, devices and network path you intend to operate; a passing result on one setup does not establish compatibility on another.
3. With reflector `Modules = auto`, each module is transcoded only while its TCD connection is present; unserved modules can still carry compatible audio. The TCD file's `Modules = A` selects the module this particular TCD instance connects to. If you deliberately require TCD for A, set `[Transcoder] Modules = A` on the **reflector** too: new streams on A can then be refused when TCD is disconnected, including streams that would otherwise carry compatible audio. Choose the behavior you want during a TCD or network outage.

**Native maintenance health check:** The fresh enhanced install expects zero TCD sessions because its listener starts disabled. Before using supervised activation or managed updates with TCD enabled, review `/var/lib/urf-config-supervisor/health-policy.json` on the reflector. With `Port` nonzero, the supervisor requires a positive `required_transcoder_sessions`; for these one-module examples, the appropriate minimum is `1`. Back up the file, keep it root-private, leave unrelated keys unchanged, and change only in a maintenance window with activation disarmed and no pending transaction. If TCD is disabled again, the required count must return to `0`. This check counts connections; confirm module and audio separately. Do not lower the count to work around a broken deployment. If activation or updates still reject your topology, stop and investigate rather than bypassing the checks.

### 8.7 Optional TCD monitoring and tuning

TCD's monitor is separate from the reflector Admin page. Set `Monitor = true`, `MonitorBindAddress = 127.0.0.1`, an unused `MonitorHttpPort` such as `18081`, a separate unused `MonitorStatsPort` for `tcdmon`, and `MonitorUser` / `MonitorPassword` in `tcd.ini`. Restart TCD and forward to the **server running TCD**, not to the reflector when the two are separate:

```sh
ssh -N -L 127.0.0.1:18081:127.0.0.1:18081 USER@TCD_SERVER
```

Open `http://127.0.0.1:18081/` on your computer. Never expose the raw monitor or stats socket publicly. The monitor shows devices, vocoders, workers and levels. Use its **Save** deliberately, with a backup; live tuning and persisted values are distinct. Keep gain, `DeviceCompand` and `DeviceChannels` at defaults until the basic path works.

| Goal | TCD settings to review |
| --- | --- |
| Assign scarce AMBE channels | `DeviceChannels = fixed` is predictable; `DeviceModules` sets priority in that mode. `pool` assigns a free channel to a new stream; make sure suitable plugin fallback is available if concurrency can exceed hardware capacity. |
| Investigate device frame loss | Check serial assignments, errors and latency first. `DeviceCompand = ulaw` or `alaw` is an option for measured serial loss; leave `linear` alone when the device is healthy. |
| Compare transcoding paths | `Transcode = direct` can skip re-encoding only where a suitable plugin supports that codec pair. `audio` uses the PCM path. Compare with matched inputs rather than assuming that changing this setting will fix silence. |
| Improve levels or check load | Review input meters and clipping first; keep automatic gain control at default settings initially. Change one gain/noise setting at a time. `Workers` controls processing parallelism. Watch queue/drop and device counters before increasing modules. See [TCD levels](../source/tcd/docs/LEVELS.md), [workers](../source/tcd/docs/WORKERS.md) and [monitor settings](../source/tcd/README.md#monitoring). |

If TCD must be stopped, `sudo systemctl stop tcd.service` only stops the separate service. With reflector `Modules = auto` the affected modules operate without transcoding; with explicit assignments, traffic on affected modules can be refused. To remove TCD from the reflector, plan a window, restore `Port = 0` in `[Transcoder]`, validate, restart and check same-codec service. Back up TCD files separately; updating or uninstalling the enhanced reflector does not manage `tcd.service` or its hardware.

## 9. Back up, update and recover

- **Back up before changing anything consequential.** Keep an access-controlled offline copy of `/usr/local/etc/urfd-ng/` (INI, local ID and ACL files, and relevant private state), plus `/var/lib/urf-config-supervisor/` for diagnostics/recovery material. Record source revision and managing host. If you use TCD, include its private INI and your approved codec/device setup separately. Treat manifest, journals, backups, API keys and TLS material as private; never copy them into Git or a support message. Preserve files and modes, and verify a restore in a separate environment before relying on the backup.
- **Update managed software:** From a trusted enhanced checkout of the desired revision, use `./update.sh` to preview. During a window, with a healthy matching install, activation disarmed and no outstanding drafts/transactions, run `sudo ./update.sh --apply` and type **`UPDATE REVIEW VM`**. The updater builds the selected checkout; it does not fetch it. It preserves configuration and attempts a rollback on caught failures. Confirm the three services, dashboard, INI revision/values, and tested traffic paths after the update. Update the separately managed TCD from a matching revision if needed.
- **Optional GitHub update channel:** [Enroll in approved software updates](APPROVED-UPDATES.md) only if you trust the maintainer's update-signing key and can accept restarts. On a fresh installation, explicit enrollment installs missing updater packages. Add `--enable-approved-update-timer` to the fresh enrollment command to start scheduled checks and process Admin requests without a separate host command; otherwise the timer stays off. After a successful check, **Admin → Maintenance → Software update** shows the signed release tag when reported by the host (for example, `urf-update-7`) and warns before you queue it. Revision and approval IDs remain in the details. The timer does not opt you into automatic installs. An ordinary push to `main` does not install software.
- **Follow an update:** **Waiting to update** means Admin confirmed your request was queued. **Host is updating** means the host reports installation in progress. Do not click **Update** again. The update may take 10–15 minutes, and the host may not report every step. Leave Admin open so it can check status automatically. The reflector will restart; sign in again when prompted. Admin checks the host again without resubmitting your request. Check the installed revision against the revision you approved. A disconnect or unavailable status does not show whether the update succeeded. If the result stays unknown, or the host reports a blocked, failed, or interrupted update, inspect the host before retrying.
- **Uninstall:** Use `./uninstall.sh` to preview, then `sudo ./uninstall.sh --apply` and type **`UNINSTALL REVIEW VM`** only when you intend to stop and remove the managed software. Check that the three managed services are stopped and confirm which configuration, backups, certificate/timer resources, OS packages and separate TCD files remain. Do not remove shared OS or certificate resources without checking what else uses them.
- **Recover:** After a failed supervised activation check **Activation status** and the service journal. If there is an interrupted software update, unknown manifest state, pending transaction journal or unexpected INI revision, do not bypass guards or delete evidence. Preserve the private state and follow [Maintenance recovery](MAINTENANCE-RECOVERY.md). A normal caught update failure and a power loss mid-update do not have the same recovery guarantees.
- **Certificate lifecycle:** Check `systemctl status certbot.timer` and, on a test installation with public HTTPS, inspect the certificate and run `sudo certbot renew --dry-run` when appropriate. A dry run is not proof a real scheduled renewal has occurred. Keep TCP 80 available for HTTP-01 and check the scoped nginx reload hook after renewals.

## 10. Troubleshoot

```sh
systemctl is-active urfd-ng.service urf-review-web.service urf-config-supervisor.service
sudo journalctl -u urfd-ng.service -u urf-review-web.service -u urf-config-supervisor.service -n 100 --no-pager
sudo ss -lntup
```

If you installed TCD, use `sudo journalctl -u tcd.service -n 100 --no-pager` as well. Read logs privately; share redacted excerpts only.

| Symptom | Check next |
| --- | --- |
| `./setup.sh` asks for a callsign before showing a menu | Run it directly from a terminal, without piped input or command-line options. If that still skips the menu, check that your checkout includes the setup-menu change. |
| Install refuses or compiler exits | Confirm a fresh Ubuntu VM, prerequisite packages, free RAM/swap/disk and port availability. Preserve retained config and diagnostics; do not rerun over an existing deployment. |
| Page loads but Admin login or live data fails | Confirm dashboard origin, `/ws`, and all three units. Check generated installed credentials, not preview credentials. Reconnect or sign in again after restart; repeated wrong attempts can trigger cooldown. |
| Dashboard reachable but no radio links | Web and radio listens are independent. Check the actual UDP bind, public-radio setting, firewall/NAT, and correct client endpoint. An SSH web tunnel is not a radio tunnel. |
| DMR hotspot denied | Check that `[MMDVM]` is enabled, the hotspot can reach the correct UDP port, the shared directory resolves its DMR ID, and the access lists allow its callsign. Check the hotspot password only if you intentionally require one (`RequireAuth = true`). If it connects but cannot use a module, check that module's MMDVM permission and the TG/slot or XLX selection. |
| Client connected but silent | Check both sides' module, TG/slot/DG-ID, module permission, access lists and blocked pairs. Check whether the audio codecs are compatible or a TCD session is required. Test each direction. |
| TCD absent or silent | Check both service logs, matching revisions, module membership, port/bind/address/secret, hardware permissions and choices for both AMBE families. Check active-stream metrics and listen for audio; lack of packets can also mean the reflector never routed the call to TCD. |
| Saved settings don't match running behavior | Identify live change versus stage-only versus manual restart. Refresh real state before retrying. Review/discard a stale draft; confirm **Activation status** and journal before assuming either success or rollback. |
| HTTPS fails or does not renew | Check DNS, TCP 80/443, ACME webroot and timer status. Check HTTPS hostname and certificate rather than retrying with browser validation disabled. |

For support, report the release revision, Ubuntu version, which documented install variant you used, the exact portal section and action, expected versus observed behavior, and a redacted log excerpt with timestamps. Keep INIs, tokens, passwords, keys, backups, and operator-specific ID databases private.

### Verification scope and technical references

Recorded verification covers native fresh install, update and uninstall; rollback after a handled update failure; dashboard access and activation; public HTTPS; selected YSF routing; and DMR authentication. It does not establish broad radio interoperability, bidirectional cross-codec performance, all external bridge or TCD deployments, all IPv6 layouts, or actual scheduled certificate renewal. See the [verification record](ACCEPTANCE.md) and the [deployment checklist](PUBLIC-ACCEPTANCE.md) to plan checks for your installation.

This guide is grounded in the checked-in [installer](../installer/wizard.py), [configuration generator](../installer/configure.py), [Admin portal](../source/dashboard/js/admin.js), [configuration manager](../source/reflector/BMConfigManager.cpp), [TCD parser](../source/tcd/Configure.cpp) and [TCD build](../source/tcd/Makefile). For uncommon protocol settings use the [upstream key reference](../source/docs/CONFIGURATION.md) and check it against the enhanced build; upstream installation examples do not replace this guide. See also [third-party notices](THIRD-PARTY-NOTICES.md).
