# URFD-NG Enhanced

Private development review — not a production release.

Enhanced digital voice reflector based on [jcmerg/urfd-ng](https://github.com/jcmerg/urfd-ng), upstream baseline `aa556acfe7cfa51705761d8f24e14a3d52ca16ac`, with web-based configuration editing, A–Z module management, backups, DMR bridge management and a transaction/rollback supervisor.

A previous native review snapshot compiled and started on Ubuntu 24.04 with 1 vCPU, approximately 1 GiB RAM and 2.5 GiB swap. The latest local review snapshot passed 48 regression tests. Source import and native acceptance testing are pending. Do not use this as an upgrade to an existing reflector.

Never commit generated INIs, passwords, keys, configuration backups, runtime state or private preview directories. Keep the repository private until release acceptance and third-party licensing review are complete.
