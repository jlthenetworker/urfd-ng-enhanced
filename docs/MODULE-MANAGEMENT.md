# Module management

The Modules section of the authenticated administration portal supports
letters A–Z. Always **Refresh saved settings** before editing.

## Live changes (supported in the beta)
Existing module protocol permissions (`ProtocolsX`) and the MMDVM dynamic
timeout: **Validate**, then **Save & Apply live**. The INI is backed up, saved
and reloaded without a restart; traffic on affected modules may be interrupted.
Verified natively: removing M17 from a module refuses new M17 links; restoring
it accepts them again, with the INI byte-identical to its original.
A module that has a DMR bridge mapping cannot have `MMDVMClient` removed until
the mapping is removed.

## Restart changes (membership, M17 port)
Select/deselect letters (or edit the M17 port), **Validate**, **Stage draft**.
Staging never changes the active INI. Rules: additions and removals are staged
separately; new modules default to M17-only; removal is refused while a module
has talkgroup, echo, transcoder, bridge, protocol-client, interlink or plugin
dependencies.

Applying a staged draft needs a controlled restart through
**Review / activate draft** → confirm `RESTART`. The full path (native
review/confirm API, background supervisor, rollback on failed health, journal
recovery after interruption, refusal of concurrent edits, exact restoration) has
passed native acceptance on disposable hosts, **but restart activation remains
disabled in beta installs**: the compiled gate is closed and no activation
marker is created. Until the operator-enable procedure ships, apply membership
or M17 port changes in a maintenance window:

1. Note the staged change, then **Discard draft**.
2. `sudo systemctl stop urf-config-supervisor urfd-ng`
3. `sudo cp -p /usr/local/etc/urfd-ng/urfd.ini /root/urfd.ini.before`
4. Edit the INI (for a new module add `DescriptionX = Module X` and
   `ProtocolsX = M17` under `[Modules]`, and the letter to `Modules =`).
5. `sudo urfd-inicheck -q /usr/local/etc/urfd-ng/urfd.ini` — if it fails, restore
   step 3's copy.
6. `sudo systemctl start urfd-ng urf-config-supervisor` and confirm
   `sudo cat /var/lib/urf-config-supervisor/health.json` shows `"healthy": true`.

Connected users disconnect during the restart. Do not edit the INI while the
supervisor or an activation is running.
