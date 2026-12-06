# Module management

The Modules section in the authenticated administration portal supports letters A–Z.
Refresh saved settings before editing. Existing module protocol permission changes may
be applied using Validate, then Save & Apply live. The reload can interrupt traffic on
affected modules. Module membership changes require a restart: select or deselect the
letters, click Validate, Stage draft, then Review / activate draft when activation is
supported and enabled. Review the proposed change and confirm the restart. Connected
users will disconnect. Check Activation status and refresh saved settings after recovery.
Do not use Save & Apply live or manually restart to apply a staged draft: staging alone
does not change the active INI. Resolve dependency errors before attempting removal.
Do not manually edit the INI during an activation. Activation is disabled by default. On a verified native review installation, use the root-only authorization procedure below. Newly created modules default to M17-only permissions in the lifecycle editor.

## Authorize restart activation

From the matching source checkout, run `sudo python3 installer/activation_control.py enable --apply` and type `ENABLE ACTIVATION`. Only do this on an installation whose manifest verifies, with no saved draft or pending transaction and a healthy supervisor. This does not restart the reflector.

To revoke authorization, run `sudo python3 installer/activation_control.py disable --apply` and type `DISABLE ACTIVATION`. Wait for any pending activation or recovery to finish first. Discard unnecessary drafts and disable activation before maintenance. Do not delete transaction journals or private rollback backups to bypass a refusal.

Only module membership and the M17 port are supported for restart activation. The loopback browser workflow and native authorization controls passed CI run #12; public dashboard module addition/removal also succeeded on the beta VPS. External bridge/transcoder operation remains an evidence gap; see the maintainer closeout decision in [acceptance](ACCEPTANCE.md).
