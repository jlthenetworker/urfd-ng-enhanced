# URFD-NG Enhanced

Private community beta — not a production release.

Enhanced digital voice reflector based on [jcmerg/urfd-ng](https://github.com/jcmerg/urfd-ng), upstream baseline `aa556acfe7cfa51705761d8f24e14a3d52ca16ac`, with web-based configuration editing, A–Z module management, backups, DMR bridge management and a transaction/rollback supervisor.

The native review installer targets fresh Ubuntu x86-64 hosts. A previous snapshot successfully compiled and started on Ubuntu 24.04 with 1 vCPU, approximately 1 GiB RAM and 2.5 GiB swap (6m33s build, peak individual process RSS about 663 MiB). CI run #13 passed native compilation, fresh install, update, failed-update recovery, browser activation and uninstall. Public HTTPS, module activation, YSF routing and DMR authentication were demonstrated; see the acceptance record for remaining evidence gaps. The maintainer closed further pre-beta testing. Do not use this as an upgrade to an existing reflector.

- [Installation guide](docs/INSTALL-ENHANCED.md)
- [Module management](docs/MODULE-MANAGEMENT.md)
- [Acceptance checklist](docs/ACCEPTANCE.md)
- [Security and release gates](docs/SECURITY-REVIEW.md)
- [Public acceptance checklist](docs/PUBLIC-ACCEPTANCE.md)
- [Maintenance recovery](docs/MAINTENANCE-RECOVERY.md)
- [Third-party notices](docs/THIRD-PARTY-NOTICES.md)
- [Development history](REVIEW-README.md)

The code retains upstream GPLv3 license texts and component notices. Review bundled third-party license obligations before public distribution. The original upstream instructions under `source/` are historical reference, not the enhanced installer instructions.

Never commit generated INIs, passwords, keys, configuration backups, runtime state or private preview directories. No operator-specific configuration is shipped.
