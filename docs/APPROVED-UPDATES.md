# Approved software updates

> **Review only:** Do not enroll a live reflector until the updater passes the disposable Ubuntu installation and rollback checks for its service layout. A successful fresh-install test does not qualify an existing Lighttpd installation.

URFD-NG Enhanced can check GitHub for updates without pulling into your working checkout. It looks for an update approved by the maintainer's signing key, not just the newest commit on `main`. An ordinary GitHub push does not restart your reflector. This lets release approval and each operator's decision to accept restarts remain separate.

## Choose when to update

- **Manual:** The host checks for a signed update. In **Admin → Maintenance → Signed software update**, review the signed release tag (for example, `urf-update-7`) and choose **Update** when the reflector is idle. The commit and signed approval IDs appear in the details. Older hosts may show the IDs without a tag. Confirm the restart warning before sending the request. The host rechecks the signature, the exact revision, and the signed tag you confirmed before it starts.
- **Automatic:** The host installs a verified new revision at its next scheduled check, without a browser confirmation. Enable this only if interruptions during the timer's schedule are acceptable. The timer must be installed and enabled separately; neither mode turns itself on unless you opt in during installation.

An update can disconnect everyone using the reflector and temporarily take the dashboard offline. **Waiting to update** means Admin confirmed the request was queued; **Host is updating** means the host reports installation in progress. You do not need to click **Update** again. A busy host or lost reply alone does not confirm queueing. After reconnecting, sign in again and check the result. Do not submit another request just because the connection dropped.

If progress is unavailable, **Dismiss update tracking** stops tracking in Admin without canceling the host request. It does not make **Update** available again; Admin needs a fresh, valid offer before you can request another update.

A normal signed update does not upgrade the installed approved-update worker. Existing hosts with an older worker still show the generic **Approved update available** label and the revision and approval IDs. With a worker that reports the signed tag, Admin shows the tag exactly as signed (for example, `urf-update-007`). The label does not change the exact revision and approval required to queue or apply an update.

## What the updater preserves

The updater distinguishes the Enhanced installer's managed nginx layout from an explicit preset for existing native Lighttpd installations. The host-installed worker isolates Git object parsing, verifies the approval with the pinned key, and builds the approved source in a sandbox. Before replacing software it verifies the enrolled receipt again. It backs up the managed files, checks the new artifacts and running services, and verifies that operator settings have not changed. On a caught failure it attempts rollback; this is not a guarantee after a power loss or forced stop. A fetched revision cannot supply its own privileged installer. Do not use this channel to migrate an upstream or Docker install, change units, or bypass the draft, activation, and recovery guards.

A configuration draft or activation in progress can block an update. Finish or discard the draft as appropriate and resolve pending recovery before trying again. If power is lost during an update, inspect the installation and use the [maintenance recovery guide](MAINTENANCE-RECOVERY.md). Do not delete a status file, backup, or journal just to make an update proceed.

## Trust the signing key deliberately

The trusted key is a software publisher key, not your dashboard password or an SSH login key. Verify the public key fingerprint with the maintainer before enabling updates. An approved update can install code that runs as root on the native host, so trusting a signing key is a decision about who can supply that code. Keep the signing private key off reflectors. Sign only a reviewed, tested revision intended for rollout.

## Opt in during a fresh managed-nginx installation

For an interactive install, answer **yes** to **Enable signed software updates from Admin?** in `./setup.sh`; see [Choose whether to enable signed software updates](INSTALL-ENHANCED.md#choose-whether-to-enable-signed-software-updates). Answering no, the default, leaves the updater off. For scripted installs, on a disposable Ubuntu VM with Python 3.12 or later and Git already installed, use a trusted, clean, root-owned checkout in a protected directory. The checkout must contain the exact reviewed revision you intend to install. From that checkout in a root login terminal, supply all three options and review the installer summary before confirming:

```sh
./setup.sh --install \
  --approved-update-installed INSTALLED_COMMIT_SHA \
  --approved-update-signing-key /path/to/publisher.pub \
  --approved-update-fingerprint PUBLISHER_FINGERPRINT
```

Use the full lowercase commit ID and an independently verified publisher fingerprint. The trusted launcher requires that commit at local `HEAD`; it verifies the Git objects and runs the installer, build, and provisioning from a private snapshot of those objects, not from the index or working tree. Ignored files and local changes are not installed. After confirmation and publisher verification, setup installs missing updater packages (`bubblewrap`, `libseccomp2`, `curl`, `openssh-client`, and `util-linux`) from the host's configured APT repositories. It does not change AppArmor or namespace restrictions. If the host blocks the sandbox, stop and inspect the host policy; do not disable protections to make updates run.

Setup provisions and enrolls the updater in **manual** mode only after the reflector is healthy and its installation manifest is recorded. To start checks without a separate host command, add `--enable-approved-update-timer` to the same `--install` command. The timer starts and is enabled for future boots only after successful enrollment. This schedules checks and processes confirmed Admin requests; it does **not** enable automatic installation. Wait for a successful check before using **Admin → Maintenance → Signed software update**. Without the separate flag, the timer stays off: follow [Start checks after enrollment](#start-checks-after-enrollment).

If updater setup fails after the reflector was installed, **do not rerun `--install`**. A policy can already be present even when setup reported an error. From the trusted checkout in a root login terminal, run `./setup.sh --approved-update-state`. This reads local enrollment records without writing anything or contacting GitHub. It reports policy and status presence, whether the status agrees with the policy, and whether a fresh recovery record exists. It does not verify native software, units, or update availability.

If only timer activation failed, manual enrollment is already complete and setup attempts to stop and disable the timer. Inspect the timer's systemd state and error before starting checks separately. `--resume-approved-update` does not accept the timer flag and is not a way to retry timer activation.

If `fresh_recovery_record` is `true`, resolve the reported provisioning problem and retry with the same trusted checkout, revision, publisher key, and verified fingerprint:

```sh
./setup.sh --resume-approved-update \
  --approved-update-installed INSTALLED_COMMIT_SHA \
  --approved-update-signing-key /path/to/publisher.pub \
  --approved-update-fingerprint PUBLISHER_FINGERPRINT
```

Resume verifies the exact receipt generated by the wizard and saved in the recovery record after verification under the native transaction lock. It reuses only matching updater files and dedicated accounts, and completes manual enrollment without reinstalling or restarting the reflector. Publication requires Linux filesystems supporting unnamed temporary files (`O_TMPFILE`) at the helper and systemd unit destinations, and a mounted `/proc`. An interruption before the recovery record is saved cannot be resumed. It neither starts nor enables the timer. If the recovery record is absent, the records disagree, or resume refuses, stop and have the host inspected before starting checks. Do not delete accounts, files, or records to force recovery.

## Install the trusted worker helpers

The commands below are for a disposable native test host during review. Run them from a trusted, verified checkout containing this updater. In addition to the native build dependencies, the host needs Python 3.12 or later, Git, `curl`, `ssh-keygen`, `prlimit`, `libseccomp2`, and a non-setuid Bubblewrap with working Linux namespaces. On Ubuntu 24.04 with AppArmor's unprivileged user namespace restriction, the disposable GitHub runner tests the stock Bubblewrap binary and can load Ubuntu's `bwrap-userns-restrict` profile from `apparmor-profiles` if needed. This is not an updater action on operator hosts. If the OS denies the sandbox or a prerequisite is missing, stop; do not disable OS security protections to make the updater run. Replace `/path/to/publisher.pub` with the path to the verified publisher public key.

```sh
ssh-keygen -lf /path/to/publisher.pub -E sha256
```

Compare the displayed fingerprint with the one you obtained from the maintainer through a trusted channel. Stop if they do not match. Use the independently obtained `SHA256:...` value for `PUBLISHER_FINGERPRINT` below. Enrollment checks the same bytes it pins, even if the public key file was replaced since you inspected it.

Provision the code only from the verified checkout. The copy step below refuses symlinked or writable installation parents and will not replace existing helpers or units. Do not execute a worker from an arbitrary checkout as root.

```sh
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin urf-update-build
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin urf-update-git
sudo /usr/bin/python3 -I -B - <<'PY'
import os, stat
from pathlib import Path

os.umask(0o077)
lib = Path('/usr/local/lib/urfd-ng')
units = Path('/etc/systemd/system')
for path in sorted({*lib.parents, units, *units.parents}):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
        raise SystemExit('Unsafe installation directory: ' + str(path))
if os.path.lexists(lib):
    info = lib.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
        raise SystemExit('Unsafe updater helper directory')
helpers = ('approved_updates.py', 'approved_update_transaction.py', 'approved_update_sandbox.py',
           'approved_update_git.py', 'approved_update_identity.py', 'approved_update_lighttpd.py',
           'maintenance.py', 'wizard.py', 'configure.py', 'https_setup.py')
files = {lib / name: Path('installer') / name for name in helpers}
files.update({units / name: Path('installer/systemd') / name for name in
              ('urf-approved-update.service', 'urf-approved-update.timer')})
if any(os.path.lexists(dest) for dest in files):
    raise SystemExit('Existing updater helpers or units found; nothing replaced')
payload = {dest: source.read_bytes() for dest, source in files.items()}
lib.mkdir(mode=0o755, exist_ok=True)
for dest, data in payload.items():
    with dest.open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        os.fchmod(stream.fileno(), 0o644)
PY
```

## Enroll a managed nginx installation

For a managed-nginx host already installed without the updater, the worker-helper provisioning above followed by the enrollment below is the existing review-only route. The fresh installer refuses an existing installation. Do not use the [one-time Lighttpd upgrader](UPGRADE-EXISTING.md) on managed nginx. If helper provisioning partially completed, inspect what was installed before retrying; the manual copy procedure does not overwrite existing helpers or units.

First bring the reflector up to a reviewed revision containing the new Admin controls using the [existing manual update procedure](https://github.com/jlthenetworker/urfd-ng-enhanced/wiki/Operator-Guide#9-back-up-update-and-recover). Substitute the exact full SHA of the commit you actually installed. Do not use the head of a checkout that may have moved since you installed it. If you cannot identify the installed commit or the wizard manifest does not verify, stop.

```sh
sudo /usr/bin/python3 -I -B /usr/local/lib/urfd-ng/approved_updates.py configure \
  --installed INSTALLED_COMMIT_SHA --signing-key /path/to/publisher.pub \
  --expected-fingerprint PUBLISHER_FINGERPRINT --mode manual
```

## First update for an existing Lighttpd installation

This preset is specifically for a native `urfd-ng.service` using `/usr/local/bin/urfd-ng`, `/usr/local/etc/urfd-ng/urfd.ini`, and a working monitor-only supervisor, with `lighttpd.service` already serving `/var/www/html/urf`. It preserves the Lighttpd service, HTTPS, routing, and site files outside the managed dashboard. It does not create a wizard manifest or certify arbitrary installed files as an existing Git revision. Other layouts are outside this preset. Verify `/urf/` and the existing same-origin WebSocket before and after the first update.

On a disposable representative host, back up the VM, check there is no pending draft or recovery, and preview the signed first update. Preview can record the verified approval number, but it does not install software or enable polling.

```sh
sudo /usr/bin/python3 -I -B /usr/local/lib/urfd-ng/approved_updates.py preview-lighttpd \
  --signing-key /path/to/publisher.pub --expected-fingerprint PUBLISHER_FINGERPRINT
```

After reviewing the offered revision and approval, and only when ready to disconnect users, replace `REVIEWED_COMMIT_SHA` and `VERIFIED_APPROVAL_OID` with those exact values. A different approval, unsupported layout, active configuration transaction or failed health check blocks the operation. A successful first installation records its own software receipt and enrolls manual mode. It does not enable the timer.

```sh
sudo /usr/bin/python3 -I -B /usr/local/lib/urfd-ng/approved_updates.py bootstrap-lighttpd \
  --signing-key /path/to/publisher.pub --expected-fingerprint PUBLISHER_FINGERPRINT \
  --candidate REVIEWED_COMMIT_SHA \
  --approval VERIFIED_APPROVAL_OID --confirm 'INSTALL VERIFIED LIGHTTPD'
```

If the first attempt is interrupted or inconclusive, do not bypass its journal or retry it. Preserve the private backup and inspect the software and services before recovery. Verify dashboard login and a radio connection before relying on the new installation.

## Start checks after enrollment

```sh
sudo /usr/bin/python3 -I -B /usr/local/lib/urfd-ng/approved_updates.py check
```

`check` verifies the channel and reports status without installing software. Expect `idle` if no newer approved update is available, or `available` with the verified candidate. For `blocked` or a command error, review the diagnostic before enabling the timer. Once you have a successful check:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now urf-approved-update.timer
systemctl list-timers urf-approved-update.timer
```

The timer normally checks about every five minutes; a manual request expires 15 minutes after it was queued. Rechecking GitHub does not extend it. For an automatic installation policy, rerun `configure` with the **currently installed** commit, the same verified public key and expected fingerprint, and `--mode automatic`. On a Lighttpd installation you must also pass `--layout lighttpd-legacy`. An approved revision can then install at the next check without a click. The host-installed worker, helpers, and units are not overwritten by reflector updates; update them separately from a trusted copy when needed.

## Stop updates or investigate a failure

Stop future timer launches, then check whether the service is still running. Let an active installation finish; stopping the timer is not the same as stopping the worker.

```sh
sudo systemctl disable --now urf-approved-update.timer
systemctl status urf-approved-update.service
```

Once the service is inactive, `sudo /usr/bin/python3 -I -B /usr/local/lib/urfd-ng/approved_updates.py disable` removes the opt-in and any pending request. The service's sanitized status is available with `sudo journalctl -u urf-approved-update.service -n 30 --no-pager`.

A refusal before any software changes, such as a draft appearing during the build, lets the host check again. In manual mode you must confirm a new offer. An interrupted or inconclusive attempt instead blocks further updates until an operator inspects the installation. For a first Lighttpd update, follow [interrupted Lighttpd first install](MAINTENANCE-RECOVERY.md#interrupted-lighttpd-first-install); do not use `reconcile` or wizard recovery for that case. For a later signed update in either layout, follow [interrupted signed updates](MAINTENANCE-RECOVERY.md#interrupted-signed-updates). Only after establishing and checking the exact prior or attempted revision, record it with:

```sh
sudo /usr/bin/python3 -I -B /usr/local/lib/urfd-ng/approved_updates.py reconcile --installed INSPECTED_COMMIT_SHA --confirm INSPECTED
```

The worker does not retry the attempted commit automatically, even after reconciliation. If you use the ordinary updater outside this worker, stop and disable enrollment first, then enroll again with the new installed revision after verifying that update.

## Approve an update (maintainer only)

The updater reads the highest-numbered annotated `urf-update-N` tag from `https://github.com/jlthenetworker/urfd-ng-enhanced.git`. The tag must be signed with the enrolled SSH key and point directly to a forward descendant of the installed revision to offer a new update. Its first message line must be `Source-SHA256: ` followed by the lowercase SHA-256 printed by the trusted maintainer tool. The host recomputes it over the reconstructed source paths, modes and bytes before building. A lightweight tag or an ordinary branch push is not an approval. The host remembers the highest verified number and its tag object even after disable and re-enrollment; removing or moving a tag is not a rollback procedure. Do not reuse tag numbers or publish an approval until you intend it to reach opted-in hosts.

Run the digest tool from trusted maintainer code, not from the candidate being approved. Substitute the next unused numeric tag, the exact reviewed commit, and the local signing key. The example uses `urf-update-1` as the first approval; do not reuse it if it already exists. The digest command only reads committed objects; run it as your ordinary user, not as root.

```sh
if source_inventory=$(/usr/bin/python3 -I -B /path/to/trusted/installer/approved_update_digest.py \
  --repo "$PWD" REVIEWED_COMMIT_SHA); then
  git -c gpg.format=ssh -c user.signingkey=/path/to/publisher-key \
    tag -s -m "$source_inventory" -m 'Approved native update' urf-update-1 REVIEWED_COMMIT_SHA
fi
```

Review that signed tag and target before publishing the tag through your normal release process. Publishing it explicitly authorizes rollout to automatic-mode hosts. This guide does not enable or publish any update on its own.
