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

These are screenshots from earlier builds. Some controls may look different in your checkout.

<img width="2836" height="1414" alt="Enhanced Admin portal screenshot 1" src="https://github.com/user-attachments/assets/f95b7003-51d1-4443-b096-b021eb2549f2" />

<img width="2896" height="1418" alt="Enhanced Admin portal screenshot 2" src="https://github.com/user-attachments/assets/434d7b84-7bfe-419c-8eeb-b2e0644edbba" />

<img width="2906" height="890" alt="Enhanced Admin portal screenshot 3" src="https://github.com/user-attachments/assets/66ecbc8d-d774-4e0a-ad96-925bcd08f7a2" />

<img width="2914" height="916" alt="Enhanced Admin portal screenshot 4" src="https://github.com/user-attachments/assets/8e5b55e5-66f1-406c-b931-c9bca627faa6" />

<img width="2908" height="1118" alt="Enhanced Admin portal screenshot 5" src="https://github.com/user-attachments/assets/1f316968-8635-499c-a1fe-6ea6d9daad4e" />

<img width="2884" height="1414" alt="Enhanced Admin portal screenshot 6" src="https://github.com/user-attachments/assets/42c73fc7-b893-4843-bb2f-0396f1c0d763" />

<img width="2338" height="1202" alt="Enhanced Admin portal screenshot 7" src="https://github.com/user-attachments/assets/2ba431a2-de53-4e09-bf56-524302e92ddc" />

<img width="2890" height="950" alt="Enhanced Admin portal screenshot 8" src="https://github.com/user-attachments/assets/c04c9408-ead4-40f9-a90b-cc3958329cd3" />

</details>

## Project status and support

This is a community beta that grew out of my own station setup. You're welcome to try it, but I can't provide full-time support. If something breaks, please open a [GitHub issue](https://github.com/jlthenetworker/urfd-ng-enhanced/issues) with your commit or version, Ubuntu version, steps to reproduce, and what you expected to happen. Redact passwords, keys, and other private details from logs or screenshots. Please don't post a full INI or backup.

Jake, N9KRG

## Upstream and license

This fork starts from URFD-NG revision `aa556acfe7cfa51705761d8f24e14a3d52ca16ac`. See the [upstream copyright and contributor credits](source/README.md#copyright), the [license](LICENSE), and the [third-party notices](docs/THIRD-PARTY-NOTICES.md).
