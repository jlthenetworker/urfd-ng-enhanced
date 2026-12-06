# Module management

The Modules section of the authenticated administration portal supports
letters A–Z. Always **Refresh saved settings** before editing.

## Live changes (always available)
Existing module protocol permissions (`ProtocolsX`) and the MMDVM dynamic
timeout: **Validate**, then **Save & Apply live**. The INI is backed up, saved
and reloaded without a restart; traffic on affected modules may be interrupted.
Verified natively: removing M17 from a module refuses new M17 links; restoring
it accepts them again, with the INI byte-identical to its original.
A module that has a DMR bridge mapping cannot have `MMDVMClient` removed until
the mapping is removed.

## Restart changes (module membership, M17 port)
Select/deselect letters (or edit the M17 port), **Validate**, **Stage draft**.
Staging never changes the active INI. Rules: additions and removals are staged
separately; new modules default to M17-only; removal is refused while a module
has talkgroup, echo, transcoder, bridge, protocol-client, interlink or plugin
dependencies.

### Restart activation is OFF by default
Applying a staged draft from the dashboard needs a controlled restart, which
the server operator must enable once, as root:

```sh
sudo urf-config-supervisor activation status
sudo urf-config-supervisor activation enable    # type: ENABLE RESTART ACTIVATION
sudo urf-config-supervisor activation disable
```

`enable` refuses unless both services are active, the monitor reports a healthy
reflector, and no activation is queued or recovering. It writes a root-private
marker and sets `activation_allowed` in the root-private health policy; the
reflector's request path needs **both**. It then waits for the monitor to
confirm, and switches itself off again if that confirmation does not arrive.

While enabled: **Review / activate draft** shows the change; confirming with
`RESTART` queues it; the supervisor checks the target port is free, stops the
reflector, writes the new INI, starts it and requires sustained authenticated
health. On failure the exact previous INI is restored and the reflector
restarted; the draft is kept. An interruption mid-restart is recovered from a
durable journal. All other configuration edits are refused while a request or
journal exists. Check **Activation status** for the result. Every activation
disconnects all users.

**Updates and uninstall refuse while activation is enabled.** Run
`sudo urf-config-supervisor activation disable` first and enable it again afterwards.

Not covered: activation with external bridges or a transcoder configured
(the health policy then has to name them explicitly), and IPv6.

### Without enabling (maintenance window)
1. Note the staged change, then **Discard draft**.
2. `sudo systemctl stop urf-config-supervisor urfd-ng`
3. `sudo cp -p /usr/local/etc/urfd-ng/urfd.ini /root/urfd.ini.before`
4. Edit the INI (for a new module add `DescriptionX = Module X` and
   `ProtocolsX = M17` under `[Modules]`, and the letter to `Modules =`).
5. `sudo urfd-inicheck -q /usr/local/etc/urfd-ng/urfd.ini`; on failure restore
   the copy from step 3.
6. `sudo systemctl start urfd-ng urf-config-supervisor` and confirm
   `sudo cat /var/lib/urf-config-supervisor/health.json` shows `"healthy": true`.

Do not edit the INI by hand while the supervisor or an activation is running.
