# Independent public deployment acceptance

Optional procedure for private beta operators; the maintainer closed mandatory pre-beta testing. Use a new disposable Ubuntu Server 24.04 x86-64 instance, never an existing reflector. Do not reuse production identities, credentials, DNS, bridge connections or transcoder settings. Record the exact Git commit under test. The earlier 1-vCPU/1-GiB/25-GB VPS succeeded with approximately 2.5 GiB total swap and one build job; this is an initial build target, not a capacity guarantee.

## Preparation
- Arrange an authorized test reflector identity and an independent DNS A record pointing to the disposable instance. No AAAA record unless IPv6 service is deliberately supported and tested.
- Obtain the private source checkout on a trusted workstation and transfer a source-only archive of the selected commit using SSH. Do not place GitHub credentials on the VPS. Verify archive checksum after transfer.
- Restrict SSH to the operator where possible. Initially deny inbound public TCP/UDP other than SSH. Install prerequisites using the enhanced installation guide, including certbot, and stop the default nginx service before opening TCP 80/443.
- Verify free RAM, swap, disk, DNS, time synchronization and trusted root-owned installation parents. Never change ownership of a shared host's system directories to force acceptance.
- Keep unrelated radio ports closed. For initial M17, YSF and MMDVM tests, allow UDP 17000, 42000 and 62030 only from authorized test clients until configuration and authentication are verified. Never expose TCP 8080, 10101 or 10102; leave TCP 10100 closed when no transcoder is configured.

## Install
Run from the extracted enhanced source root in an unrecorded terminal. Let setup request `sudo` itself:
```sh
./setup.sh --install --https --public-radio
```
Choose and confirm a unique web Admin password. Supply the authorized identity, literal module letters (e.g. ABC), comma-separated protocols, hostname, certificate email and actual public IPv4. Confirm the fresh-VM prompt. Do not share credentials or private configuration output. MMDVM requires configured hotspot authentication; it is not automatically provisioned. No external bridges, transcoding or directory registration are automatically enabled.

## Evidence and pass/fail gates
1. Record build elapsed time, peak RSS, RAM/swap/disk, exit status, exact source commit, and active state of urfd-ng, urf-review-web and urf-config-supervisor. Verify the root-private health report is healthy and activation is initially disabled.
2. Run `sudo ss -lntup`. Verify selected radio UDP listeners bind publicly, while admin TCP 10101, WebSocket TCP 10102 and private HTTP 8080 bind only to loopback. Check the cloud firewall as well. From an external host, confirm TCP 80/443 respond and internal TCP ports do not. UDP reachability requires protocol-level tests, not a successful UDP send alone.
3. From an independent browser, confirm trusted HTTPS certificate, correct hostname, HTTP redirect, successful admin login and secure WebSocket connection. Never bypass certificate validation. Confirm wrong-origin and absent-origin requests to /ws fail; do not print credentials, cookies or tokens.
4. Confirm `sudo systemctl is-active certbot.timer` and `sudo certbot renew --dry-run`. Exercise the scoped deploy hook with the correct RENEWED_LINEAGE environment on this test host and confirm nginx reload and HTTPS still work. A dry-run alone does not establish that the deploy hook ran or a real renewal occurred.
5. Enable activation using the documented root-only utility. Test adding an unused module, cancelling an activation, confirming the restart, reauthenticating over WSS and removing the test module. Compare private INI checksums before/after without sharing the file. Disable activation and discard unwanted drafts before maintenance.
6. Using authorized external hotspots/radios, verify protocol-specific connect, transmit and receive for M17, DMR and YSF. Test allowed and denied module permissions and disconnect behavior. Do not claim cross-codec voice success without an actual transcoder. Record each test separately.
7. If testing a bridge or remote transcoder, use a separate authorized test endpoint, a private network or restricted source IP firewall rule, unique credentials and explicit health requirements. Do not connect the test reflector to production talkgroups or use production AMBE sessions without a separate operator-approved plan. These integrations are not automatically configured by this installer.
8. Verify maintenance manifest, successful update/uninstall if desired, and configuration preservation. CI already verifies private install, update, failed-update rollback, browser activation and uninstall; public HTTPS maintenance is an additional gate.

## Cleanup
After collecting redacted evidence, remove test DNS records and delete the disposable VPS and separately billed resources. If retaining certificates or backups, protect them as secrets. A stopped VM may still incur charges.

Record only observed results. A skipped test is not a pass; the maintainer has closed mandatory pre-beta acceptance.
