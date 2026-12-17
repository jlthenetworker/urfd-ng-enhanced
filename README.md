# URFD-NG Enhanced

**An independent fork of URFD-NG focused on native deployment and the web Admin portal.**

[URFD-NG](https://github.com/jcmerg/urfd-ng) is the work of **Jens-Christian Merg (DL4JC)** and contributors, building on the original [URFD](https://github.com/n7tae/urfd) by **Thomas A. Early (N7TAE)** and contributors. The core reflector, radio protocols, and transcoder come from that upstream work.

A reflector gives stations a place to talk. Its modules are lettered rooms, A through Z. You might use module A for local chat and module B for a net, then choose which protocols each room allows. The dashboard shows who's on the air, which modules are in use, and the last-heard list as traffic comes in.

I started this fork because I wanted to make everyday changes to my own reflector from the browser instead of opening an SSH session every time. My work here is on how you install, update, and manage URFD-NG, not on creating a new reflector or radio protocol.

[Documentation Wiki](https://github.com/jlthenetworker/urfd-ng-enhanced/wiki/Documentation) · [Native installation](https://github.com/jlthenetworker/urfd-ng-enhanced/wiki/Native-Installation) · [Operator guide](https://github.com/jlthenetworker/urfd-ng-enhanced/wiki/Operator-Guide) · [See my URF dashboard](https://m17mke.ddns.net/urf/) · [Report a bug](https://github.com/jlthenetworker/urfd-ng-enhanced/issues)

## What Enhanced changes for operators

- **Set up the upstream modes you use.** The native setup lets you select M17, DMR, YSF/System Fusion, D-Star, P25, NXDN, and URF peering. You don't have to enable them all. Audio between incompatible codecs needs a separately configured transcoder; sharing a module is not enough on its own.
- **Make routine changes in Admin.** Rename an existing module, change which protocols it allows, or adjust the incoming DMR hotspot timeout. For a name change, click **Save changes** and the new name appears on the dashboard without restarting the reflector.
- **Plan changes that need a restart.** Adding or removing module letters or changing the M17 listening port saves a draft. On a supported native install, you can authorize a restart separately. The supervisor checks that the reflector comes back healthy and attempts to restore the previous configuration if those checks fail. Saving alone never restarts the reflector.
- **Manage outbound DMR bridges.** In the DMR Network Manager, edit the master, talkgroup, module, and timeslot for an outbound client. This is separate from the settings for incoming hotspots. A fresh install leaves the outbound client disabled. Only configure a link that the remote network permits.
- **See what changed.** Admin lists configuration backups and lets you preview supported settings without exposing stored credentials or restoring the entire file.

## Try it on a fresh Ubuntu VM

Start with a dedicated **Ubuntu Server 24.04 x86-64** VM. Follow the [native installation guide](https://github.com/jlthenetworker/urfd-ng-enhanced/wiki/Native-Installation) for prerequisites, then run `./setup.sh` from the repository root. The wizard lets you start privately and choose public HTTPS and public radio service separately. For a first install, one module and one protocol are enough to check that your radio or hotspot can connect.

This is a fresh native install, not an in-place upgrade for upstream URFD or a shared web server. For installer details specific to your checkout, see the [versioned installation reference](docs/INSTALL-ENHANCED.md). For an existing Enhanced install, see [backup, update and recovery](https://github.com/jlthenetworker/urfd-ng-enhanced/wiki/Operator-Guide#9-back-up-update-and-recover).

A previous Ubuntu 24.04 snapshot compiled and started on 1 vCPU, about 1 GiB RAM, and 2.5 GiB swap. That build took 6m33s, with a peak individual process RSS of about 663 MiB. That's a build reference, not a sizing recommendation for busy reflectors or transcoding. See the [acceptance notes](docs/ACCEPTANCE.md) for what was tested.

## Screenshots

<details>
<summary>See the enhanced Admin portal</summary>

Captured from a fresh demo install (callsign URF999, example hosts only). Password fields are shown empty.

<img width="2880" height="1800" alt="Enhanced Admin portal: Admin overview with section index" src="docs/images/admin-overview.png" />

<img width="1920" height="520" alt="Enhanced Admin portal: Talkgroups" src="docs/images/admin-talkgroups.png" />

<img width="1920" height="868" alt="Enhanced Admin portal: URF Peer Links" src="docs/images/admin-urf-peer-links.png" />

<img width="1920" height="870" alt="Enhanced Admin portal: XLX Peer Links" src="docs/images/admin-xlx-peer-links.png" />

<img width="1920" height="1172" alt="Enhanced Admin portal: Access lists" src="docs/images/admin-access-lists.png" />

<img width="1920" height="460" alt="Enhanced Admin portal: Credentials" src="docs/images/admin-credentials.png" />

<img width="1920" height="658" alt="Enhanced Admin portal: DMR networks" src="docs/images/admin-dmr-networks.png" />

<img width="1920" height="1100" alt="Enhanced Admin portal: Maintenance and signed updates" src="docs/images/admin-maintenance.png" />

**Reflector configuration**

<img width="1920" height="1250" alt="Enhanced Admin portal: Reflector configuration, identity and modules" src="docs/images/admin-reflector-config-identity-modules.png" />

<img width="1920" height="1250" alt="Enhanced Admin portal: Reflector configuration, module cards" src="docs/images/admin-reflector-config-module-cards.png" />

<img width="1920" height="1250" alt="Enhanced Admin portal: Reflector configuration, protocol settings" src="docs/images/admin-reflector-config-protocols.png" />

<img width="1920" height="1208" alt="Enhanced Admin portal: Reflector configuration, databases and advanced" src="docs/images/admin-reflector-config-databases-advanced.png" />

</details>

## Project status and support

This is a community beta that grew out of my own station setup. You're welcome to try it, but I can't provide full-time support. If something breaks, please open a [GitHub issue](https://github.com/jlthenetworker/urfd-ng-enhanced/issues) with your commit or version, Ubuntu version, steps to reproduce, and what you expected to happen. Redact passwords, keys, and other private details from logs or screenshots. Please don't post a full INI or backup.

Jake, N9KRG

## Upstream and license

This fork starts from URFD-NG revision `aa556acfe7cfa51705761d8f24e14a3d52ca16ac`. See the [upstream copyright and contributor credits](source/README.md#copyright), the [license](LICENSE), and the [third-party notices](docs/THIRD-PARTY-NOTICES.md).
