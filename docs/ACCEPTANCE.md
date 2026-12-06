# Release acceptance checklist

Disposable environments only. Never aim tests at the existing production reflector.

Evidence key: **LXD** = fresh `ubuntu:24.04` system container (unmodified stock
`/usr/local` permissions) on the maintainer's agent host, driven by
`tests/lxd-acceptance.sh`. **CI** = GitHub-hosted `ubuntu-24.04` runner via
`.github/workflows/ubuntu-review.yml`. **VPS** = real public host.

| Gate | Status | Evidence |
|---|---|---|
| C++ compiles with native validator (Ubuntu 24.04) | ✅ | CI run #3 (b5f5a6d); LXD 2026-12-06 (this snapshot) |
| Regression suite, no skips as root | ✅ 54 tests | LXD 2026-12-06 |
| Secret/identifier scan, tree + history | ✅ tree + local history; ⏳ GitHub history | `tests/secret_scan.sh`; CI step added (optional private `URF_FORBIDDEN_REGEX` secret) |
| Fresh install, services, authenticated monitor, dashboard | ✅ | CI #3; LXD (stock permissions, hardened units) |
| Update preserves byte-identical INI | ✅ | CI #3; LXD |
| Failed update restores previous software | ✅ | LXD `tests/native_maintenance_acceptance.py` (injected non-starting binary → rollback, manifest verified, services healthy) |
| Uninstall preserves data, stops services | ✅ | CI #3; LXD |
| Activation: A–Z add/remove, exact baseline | ✅ | LXD `tests/native_activation_acceptance.py` |
| Activation: successful M17 port change + reversal | ✅ | LXD (new UDP listener verified) |
| Activation: occupied port, injected health failure, interruption + journal recovery | ✅ | LXD (real systemd stop/start) |
| Activation: concurrent mutation (queued, held lock, stale draft, stale revision) | ✅ | LXD |
| Activation: background supervisor under its systemd sandbox | ✅ | LXD |
| Activation off by default: C++ API closed unarmed, with marker only, with policy only | ✅ | LXD 2026-12-06 harness phase 0 + CI run #7 |
| Operator `activation enable/disable` (typed confirmation, monitor confirmation, revert) | ✅ | LXD phases 0/3; 5 unit tests (wrong confirmation, pending request, held lock, unconfirmed revert) |
| Activation: authenticated C++ review → confirm `RESTART` → queue → supervisor, installed binary | ✅ | LXD phase 3 (port + membership) |
| Update/uninstall refused while activation enabled | ✅ | LXD `native_maintenance_acceptance.py` |
| Native C++/Python candidate hash agreement | ✅ | Draft records `candidate_revision`; engine refuses mismatch (unit + native) |
| Bridge/transcoder topology under activation | ❌ not tested | Health policy fails closed unless explicitly configured |
| HTTPS: automated webroot issuance, redirect, verifying TLS | ✅ local ACME (Pebble) | LXD `tests/native_https_acceptance.sh`; ⏳ real DNS + Let's Encrypt |
| WSS Origin policy (same → 101, cross/missing → 403) | ✅ | LXD |
| Renewal + certificate-scoped deploy hook reload | ✅ forced renewal (Pebble) | LXD; ⏳ real `certbot.timer` on VPS |
| Admin 10101 / WS 10102 / HTTP 8080 loopback only | ✅ | LXD (inside, and unreachable from another host) |
| Public radio: selected UDP on 0.0.0.0, unselected absent | ✅ | LXD `--public-radio` |
| M17 link/relay between two clients, payload intact; NACK unknown module | ✅ | LXD loopback, non-loopback interface, and from another host across the LXD bridge |
| YSF poll answered; MMDVM unknown ID refused | ✅ | LXD |
| Live module permission apply (M17 refused, then restored) | ✅ | LXD, INI byte-identical afterwards |
| Real radios / hotspots (M17, DMR via openSPOT/MMDVM, YSF) over the internet | ⏳ | Needs VPS + operator radios |
| GitHub Actions, all three jobs | ✅ run #7 (`f711c82`, includes activation switch); run #6 (`c9c0707`) | https://github.com/jlthenetworker/urfd-ng-enhanced/actions/runs/47666822690 |
| Third-party licensing inventory | ✅ | `THIRD-PARTY-NOTICES.md` (engineering review, not legal advice) |
| Independent operator install (Phase 11J) | ⏳ | — |

Not covered by any test: real power loss, IPv6, transcoder hardware, external
bridges, directory registration, long-duration load, audio quality.
