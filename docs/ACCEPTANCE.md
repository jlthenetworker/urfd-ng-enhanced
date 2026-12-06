# Release acceptance checklist

Use disposable environments only. Never aim tests at the existing production reflector. GitHub Actions can cover local regressions and compilation on Ubuntu 24.04; the optional native job additionally exercises install/update/uninstall on its disposable hosted VM. Hosted runner capacity is not representative of a 1 GiB VPS.

- [x] Exact latest C++ sources compile with the native validator on Ubuntu 24.04.
- [x] All 48 local regression tests pass (no skipped root/proxy tests in CI).
- [x] Native fresh install, service startup, authenticated monitor, and loopback dashboard pass.
- [x] Native update preserves byte-identical INI and succeeds; uninstall preserves private operator data and stops managed services.
- [x] Failed native update restores previous software and manifest, retains private backup and preserves operator data.
- [x] Document manual maintenance recovery after power loss (guidance only; not runtime-tested). See [maintenance recovery](MAINTENANCE-RECOVERY.md).
- [x] Automated HTTPS issuance, authenticated public dashboard, renewal dry-run and manually invoked scoped reload hook on a disposable VPS. Actual scheduled renewal not observed.
- [x] Public IPv4 radio listeners for M17/DMR/YSF and loopback-only internal TCP listeners; external YSF connection, inbound transmission and DG-ID routing A/B/C, live YSF permission denial/restoration; DMR hotspot connection after local ID lookup provisioning.
- [ ] Independently evidenced M17 traffic, DMR voice routing and bidirectional audio; operator reports all good but detailed evidence was not supplied. Testing closed at operator request.
- [x] Native generic supervisor: C++ validate/stage, add all 26 modules, remove added modules, authenticated runtime permissions, occupied UDP port rejection, exact rollback after injected health failure, and recovery after injected interruption.
- [x] Authenticated activation API request, actual supervisor daemon queue processing, dual authorization gates, invalid confirmation and stale revision rejection, concurrent write protection on a loopback installation.
- [x] Native operator enable/disable workflow, including preview, explicit confirmation, staged draft refusal, lock contention and unchanged INI/PID.
- [x] Chromium loopback dashboard: authentication, module checkbox selection, validate/stage, cancel/confirm, actual restart, reauthentication, history and exact INI restoration.
- [x] Public dashboard module addition/removal via authenticated restart activation, with two successful activation history entries and original module membership restored.
- [ ] Native bridge/transcoder health policy with external endpoints. Keep activation off by default.
- [x] Heuristic tracked-source and reachable Git history audit: zero findings at audited commit.
- [ ] Complete manual credential/provenance and third-party licensing review, release notes and independent operator install.

Prior evidence: a previous review build passed initial install and manual HTTPS setup on a 1-vCPU/1-GiB Ubuntu 24.04 VPS; production-specific module lifecycle and rollback passed isolated testing. These are not substitutes for testing this exact generalized snapshot.

CI evidence: [Ubuntu review acceptance run #3](https://github.com/jlthenetworker/urfd-ng-enhanced/actions/runs/47635291718), commit `b5f5a6d93a05b9b5bd220f0871beba4485ecde1c`, both jobs successful on December 6, 2026. Hosted runner installation parent permissions were secured before install; this does not validate unmodified host permissions, public HTTPS, public radio traffic or native activation.

CI evidence: [run #5](https://github.com/jlthenetworker/urfd-ng-enhanced/actions/runs/47638006462), commit `a600421e05a62bc32c610ff9ca1908c21db4b19e`: both jobs passed; real restart/rollback operations with directly submitted queue and injected failures, not end-to-end activation API or daemon queue processing.

CI evidence: [run #9](https://github.com/jlthenetworker/urfd-ng-enhanced/actions/runs/47671024943), commit `409c37108c7245dd3354bfaae89d91e2115ce0a2`: both jobs successful, including native authenticated activation and concurrency acceptance. Public deployment and browser activation remain unverified.

CI evidence: [run #12](https://github.com/jlthenetworker/urfd-ng-enhanced/actions/runs/47675485230), commit `be910925b33996a056f55b4ed0332aec738af9fa`: both jobs passed, including native operator controls and actual Chromium dashboard activation through loopback WS. Public TLS, radio traffic, bridge/transcoder integration, failed maintenance recovery and final licensing/secret review remain open.

Audit evidence: [Release source audit run #1](https://github.com/jlthenetworker/urfd-ng-enhanced/actions/runs/47677910786), commit `1eb69bf35cccef63320684c47729320466dfc076`: 482 path/blob pairs in 29 commits, zero findings. This heuristic check is not a comprehensive secret scan or licensing certification.

CI evidence: [run #13](https://github.com/jlthenetworker/urfd-ng-enhanced/actions/runs/47678258546), commit `e671ff2d02eb123f0054d4d605f48f8a855a5d4c`: both jobs passed, including actual failed-update health check and rollback. Power-loss recovery was not exercised.

Public test procedure: [independent deployment acceptance](PUBLIC-ACCEPTANCE.md).

## Public beta closeout — December 6, 2026

Operator supplied successful installer, service, listener, HTTPS redirect, certificate renewal simulation and reload-hook output on Ubuntu 24.04.5, 1 vCPU, 961 MiB RAM, 2.5 GiB swap. Idle memory used: 304 MiB, available: 656 MiB. Browser screenshots evidenced public module addition/removal and YSF inbound routing; operator confirmed live permission denial/restoration. DMR authentication initially failed because the generated local DMR ID database was empty; adding the operator's verified ID/callsign mapping resolved the connection. Do not ship that personal mapping. Automatic directory provisioning remains unimplemented. The operator requested no further testing. This is a private beta review snapshot, not a fully accepted public release. Independent operator installation, manual licensing/provenance and credential review, external bridge/transcoder tests, and real audio forwarding evidence remain open. Rotate any test credentials exposed in troubleshooting or destroy the disposable instance. Do not store credentials or personal radio identifiers in the repository.

## Maintainer closeout decision

The maintainer has elected to close Phase 11 acceptance and proceed with community-supported beta distribution without additional integration tests or licensing review. Outstanding checklist items remain historical evidence gaps, not independently verified passes. Future defects and compatibility reports should be submitted through [GitHub Issues](https://github.com/jlthenetworker/urfd-ng-enhanced/issues). This decision does not waive applicable third-party license obligations. Keep credentials and private configuration out of issue reports.
