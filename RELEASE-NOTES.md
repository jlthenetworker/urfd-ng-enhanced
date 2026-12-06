# URFD-NG Enhanced — first private beta (proposed tag v0.11.0-beta.1) — release notes draft

**Status: private beta candidate. Not yet released.** Publish only after the
remaining items under "Before tagging" are complete.

Based on URFD-NG 4.43.6 (jcmerg/urfd-ng `aa556acf`). GPL-3.0; see
`THIRD-PARTY-NOTICES.md`.

## What it is
A native (non-Docker) installer and configuration-management portal for a
URFD-NG digital-voice reflector on a fresh Ubuntu 24.04 VPS: guided install,
unique credentials, loopback-only administration, optional public HTTPS
dashboard (Let's Encrypt) and optional public radio listeners, manifest-based
update with rollback and data-preserving uninstall.

## Changes in Phase 11I
- Native C++ stage records the SHA-256 of the validated candidate for every
  restart draft; the supervisor refuses activation unless its independent
  rendering is byte-identical.
- Restart activation (module membership, M17 port from the dashboard) is now
  built in but OFF by default; the operator enables it per server with
  `sudo urf-config-supervisor activation enable` (typed confirmation; monitor
  confirms or it reverts) and disables it with `... activation disable`. The C++
  request path now requires both the marker and the policy flag, and
  re-validates every draft's candidate. Update/uninstall refuse while enabled.
- systemd hardening for `urfd-ng` and the dashboard nginx unit (fresh installs).
- New acceptance tooling: extended native activation harness (successful port
  change, concurrency, background supervisor, authenticated API), failed-update
  rollback test, HTTPS/WSS/renewal test against a local ACME CA, radio protocol
  smoke test with M17 media relay and live permission check, secret/identifier
  scanner, LXD runner mirroring CI; CI gains secret scan,
  protocol smoke, rollback and HTTPS/public-radio jobs, and failure diagnostics.
- Harness fixes: container-safe disposable guard, full fixture cleanup
  (history file, bytecode), readiness wait after injected interruption.
- Documentation rewritten from evidence: install/update/uninstall/purge, module
  management, security review, acceptance matrix.

## Known limitations
- Restart activation is off until the operator enables it; it is not tested
  with bridges or a transcoder configured. Disable it before update/uninstall.
- Services run as root (confined by systemd); unprivileged user pending.
- No transcoder, bridges, directory registration or IPv6 health support.
- `update.sh` does not change systemd units and does not verify signatures.
- No automatic recovery from power loss during update.
- Real Let's Encrypt issuance with this exact build, and real radio/hotspot
  traffic over the internet, are pending VPS verification.

## Before tagging
1. Push to the private repository; run the workflow with `native_install=true`;
   all three jobs green on the release commit.
2. One disposable VPS: real DNS + Let's Encrypt, real M17/DMR/YSF radios.
3. Tag, attach source archive + SHA256SUMS, share privately with the Phase 11J operator.
