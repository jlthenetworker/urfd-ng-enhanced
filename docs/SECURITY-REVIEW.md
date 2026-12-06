# Security and release gates

- No live operator INIs, logs, credentials, backups, Git history or certificates belong in source control.
- Default installation is loopback-only; public HTTPS and public radio are separate opt-ins. TLS protects the web connection, not every radio protocol.
- The proxy overwrites X-Forwarded-For and rejects mismatched or absent WebSocket Origin headers. Local HTTP/TLS proxy regressions passed; native browser WebSocket activation passed on loopback; public authenticated dashboard activation succeeded; external negative-origin checks were not evidenced.
- New AmComm connection creation requires an explicitly supplied password. The native C++ build passed; dedicated authenticated bridge creation testing remains open.
- A rejected activation queue is handled under the transaction lock, preserving the draft. Restart activation defaults off and requires a root-owned marker plus enabled policy; use the documented operator utility, never manual marker edits.
- Admin credentials and backups must stay root-private. Direct manual edits are outside cooperative transaction protection.
- The installer and services currently run with root privileges where required by the existing transaction implementation; review privilege reduction before broad public release.
- Security regression tests and known-identifier scans are not a comprehensive security audit. Review third-party licensing, upstream example credentials, source and Git history, and build/dependency provenance before distribution.
- The maintainer authorized private community beta distribution; remaining evidence gaps and licensing obligations are retained in ACCEPTANCE.md. Public distribution is not authorized.
