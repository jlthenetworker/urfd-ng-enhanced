# Security and release gates

- No live operator INIs, logs, credentials, backups, Git history or certificates belong in source control.
- Default installation is loopback-only; public HTTPS and public radio are separate opt-ins. TLS protects the web connection, not every radio protocol.
- The proxy overwrites X-Forwarded-For and rejects mismatched or absent WebSocket Origin headers. Local HTTP/TLS proxy regressions passed; native WebSocket behavior still needs testing with this exact build.
- New AmComm connection creation requires an explicitly supplied password. This change needs native C++ compilation and authenticated API verification.
- A rejected activation queue is handled under the transaction lock, preserving the draft. The native request bridge and default installer keep restart activation disabled. Do not arm this review snapshot manually.
- Admin credentials and backups must stay root-private. Direct manual edits are outside cooperative transaction protection.
- The installer and services currently run with root privileges where required by the existing transaction implementation; review privilege reduction before broad public release.
- Security regression tests and known-identifier scans are not a comprehensive security audit. Review third-party licensing, upstream example credentials, source and Git history, and build/dependency provenance before distribution.
- No public release until acceptance gates in ACCEPTANCE.md pass and documented limitations are communicated.
