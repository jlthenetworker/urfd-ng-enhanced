# Security review (Phase 11I, private beta)

Engineering review of this snapshot. Not a comprehensive audit or penetration test.

## Exposure model
- Default install: radio listeners, admin API (TCP 10101), internal WebSocket
  (10102) and dashboard HTTP (8080) all on loopback. `--https` and
  `--public-radio` are separate opt-ins. Verified: admin/WS/8080 remain
  loopback-only with both options enabled and are unreachable from another host.
- TLS protects the dashboard connection only; radio protocols are cleartext UDP
  by design (MMDVM uses salted SHA-256 login).
- nginx overwrites `X-Forwarded-For` with the real peer and rejects WebSocket
  upgrades with a missing or foreign `Origin` (verified natively over TLS).

## Authentication
- Admin password: 192-bit random (`secrets.token_hex(24)`) per install, stored
  only in root-private `urfd.ini`; never printed by the wizard.
- Admin login: constant-time comparison; per-source exponential back-off;
  tokens expire. Dashboard logins are keyed by the proxied client address.
- MMDVM: `RequireAuth = true`; IDs absent from the DMR ID DB are refused
  (verified). Upstream behaviour retained: an MMDVM user configured with an
  **empty** password is accepted without a hash check — do not create those.

## Privileges and confinement
- All three services run as root (the transaction design depends on root-owned
  private files). Mitigations in fresh installs:
  - `urfd-ng`: `ProtectSystem=strict`, writes only `/usr/local/etc/urfd-ng`,
    `NoNewPrivileges`, `ProtectHome`, `PrivateTmp`, kernel tunables/modules/
    cgroups protected, SUID/SGID and realtime restricted, address families
    limited to UNIX/INET/INET6/NETLINK (`systemd-analyze security`: 7.3 MEDIUM).
  - `urf-config-supervisor`: `ProtectSystem=strict`, writes only state and
    config directories, `NoNewPrivileges`.
  - `urf-review-web` (nginx master as root, workers as `www-data`):
    `ProtectSystem=full`, `ProtectHome`, `PrivateTmp`, `NoNewPrivileges`.
- Running the reflector as an unprivileged user is the main open hardening item.

## Configuration transactions
- Restart activation is built in but OFF by default. The C++ request path and
  the supervisor each require BOTH a root-private marker and
  `activation_allowed: true` in the root-private health policy (verified: either
  alone keeps the API closed). Only the root command
  `urf-config-supervisor activation enable` creates them, after typed
  confirmation, under both transaction locks, with healthy services and no
  pending request; it reverts itself unless the monitor confirms.
  Updates and uninstall refuse while it is enabled.
- The C++ side re-validates every draft at review/confirm time and refuses if
  the natively rendered candidate changed since staging.
- The engine re-renders the candidate independently and refuses to activate
  unless its SHA-256 equals the natively validated `candidate_revision`.
- All mutating admin commands are serialized by a root-private lock and refused
  while a request or recovery journal exists (verified natively).
- Manual INI edits are outside this protection.

## Secrets and identifiers
- `tests/secret_scan.sh` scans tree and full Git history for private keys and
  common token formats, secret assignments in `.ini/.conf`, tracked generated
  files, and optional operator identifiers from a private CI secret
  (`URF_FORBIDDEN_REGEX`). Passed on this snapshot's tree; the GitHub
  repository history must be scanned by CI.
- No production INIs, credentials, certificates or logs are in the tree.
  Upstream author callsigns in copyright notices are intentional.

## Build/dependency provenance
- Build uses Ubuntu 24.04 archive packages only; no network fetches during build.
  OpenDHT and SQL backends disabled. CI uses `actions/checkout@v4` and archive
  packages (`pebble`, `certbot` only in the test job).
- Updates are local-source only and unauthenticated: the operator must obtain
  releases from the private repository and review them.

## Open items before wider release
1. Unprivileged reflector service user.
2. Signed/tagged releases and checksum verification in `update.sh`.
3. Unit hardening for existing installs (updater does not change units).
4. Activation with bridges/transcoders; IPv6 health model.
