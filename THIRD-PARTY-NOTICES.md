# Third-party notices

URFD-NG Enhanced is a modified version of URFD-NG and is distributed under the
GNU General Public License version 3 (see `LICENSE`). Upstream baseline:
jcmerg/urfd-ng commit `aa556acfe7cfa51705761d8f24e14a3d52ca16ac` (URFD-NG 4.43.6),
by Jens-Christian Merg DL4JC, based on urfd by Thomas A. Early N7TAE, with
code by Jean-Luc Deltombe LX3JL, Luc Engelmann LX1IQ, Doug McLain AD8DP and
other contributors (see `source/README.md`). File-level copyright notices are
retained and must not be removed.

## Components contained in this source tree

| Component | Location | License | Notes |
|---|---|---|---|
| URFD-NG reflector | `source/reflector/` | GPL-3.0-or-later (most files); a few files GPL-2.0-or-later | Modified; modifications are GPL-3.0 |
| SHA256, DMR embedded LC, M17 CRC | `source/reflector/SHA256.*`, `DMREmbeddedLC.*`, `M17CRC.*` | MIT (per file header) | Compatible with GPL-3.0 |
| tcd transcoder | `source/tcd/` | GPL-3.0 (`source/tcd/LICENSE`) | Source only; not built or installed by the wizard |
| Codec 2 (subset) | `source/tcd/codec2/` | LGPL-2.1 (`licenses/LGPL-2.1.txt`) | Source only; not built by the wizard |
| Dashboard | `source/dashboard/` | GPL-3.0 (project) | Modified upstream dashboard |
| Saira font license | `source/dashboard/fonts/SAIRA-OFL.txt` | SIL OFL 1.1 | Font binaries are **not** shipped; CSS falls back to system fonts |
| Installer, supervisor, tests | `installer/`, `supervisor/`, `tests/` | GPL-3.0 (project) | New in this distribution |

## System libraries used at build/run time (not redistributed)

Installed from Ubuntu 24.04 packages by the operator and dynamically linked
(or header-only at build time). They are not included in this repository or
in a source release.

| Package | License |
|---|---|
| libcurl (libcurl4-gnutls-dev, uses GnuTLS) | curl license (MIT-style); GnuTLS LGPL-2.1-or-later |
| Opus (libopus-dev) | BSD-3-Clause |
| OpenSSL 3 (libssl-dev) | Apache-2.0 (compatible with GPL-3.0) |
| libwebsockets (libwebsockets-dev) | MIT |
| nlohmann/json (nlohmann-json3-dev, header-only) | MIT |
| nginx (runtime reverse proxy, separate process) | BSD-2-Clause |
| certbot (optional, separate process) | Apache-2.0 |
| Pebble (CI/test only, never installed by the wizard) | MPL-2.0 |

OpenDHT and the SQL credential backends are disabled in the native build
(`DHT=false CRED_*=false`) and are therefore not linked.

## Obligations when distributing

* Provide complete corresponding source (this repository at the released tag)
  with any binary you distribute, under GPL-3.0.
* Keep `LICENSE`, `licenses/`, this file and all file headers.
* Mark your own modifications. Do not add further restrictions.

This notice is a good-faith engineering inventory, not legal advice.
