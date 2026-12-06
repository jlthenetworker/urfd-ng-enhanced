# Phase 11C — configuration generator (development only)

From the root of this review tree, run `python3 tests/test_configure.py` for local tests. To generate a private, non-installed example:

```sh
python3 installer/configure.py ./private-config --callsign URF999 --url https://reflector.example.com --modules ABC --protocols M17
```

Use your own assigned reflector identity and URL for actual operation. The example is not intended for registration. Output directory must not already exist. The generator writes 0700 directories and 0600 files, creates a unique administrator password, and never prints passwords or starts services. The default binds to loopback, disables directory registration/DHT, external bridges, transcoding and optional protocols. Access lists start empty; an empty whitelist is not a deny-all list. Public deployment requires explicit network configuration and firewall review. HTTPS provisioning is not performed. The data-dir setting determines target INI paths, not the staging output directory. For native validation in a disposable environment, set `--data-dir` to the absolute new output directory and run the compiled `inicheck -q` against that output's urfd.ini. Do not copy these files into an existing production installation.

Use `--protocols M17,YSF,MMDVM` to choose supported initial protocols; P25 and NXDN additionally require operator-supplied IDs. Every selected module starts with the same protocol list; per-module customization follows through the portal. Local ID lookup files are empty initially; the eventual wizard must support populating or configuring them. No bridge credentials or mappings are preloaded; bridge setup and upstream example password review remain future work. TCD output is optional (`--tc-modules A --sessions 1`); remote setups also require explicit `--tc-bind` and `--tc-host`. Matching independent transcoder credentials are generated; actual codec/device setup and connectivity must be verified on the target machine. The health policy is a staged input, not installed. Session count alone does not prove per-module transcoding health. Restart activation remains disabled.

Local tests exercise Python generation and the review activation engine's pure endpoint/session policy functions, not the native INI validator, actual daemon, codec hardware, or systemd. This is not an installer or release.
