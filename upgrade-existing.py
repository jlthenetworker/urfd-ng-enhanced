#!/usr/bin/env python3
"""One-time assisted upgrade for a supported existing Lighttpd reflector."""
import argparse
import importlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

PYTHON = '/usr/bin/python3'
SYSTEMCTL = '/usr/bin/systemctl'
ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C', 'LC_ALL': 'C'}
WORKER = '/usr/local/lib/urfd-ng/approved_updates.py'
TIMER = 'urf-approved-update.timer'
SERVICE = 'urf-approved-update.service'
FILES = ('approved_updates.py', 'approved_update_git.py', 'approved_update_identity.py',
         'approved_update_lighttpd.py', 'approved_update_sandbox.py', 'approved_update_transaction.py',
         'maintenance.py', 'wizard.py', 'configure.py', 'https_setup.py',
         'legacy_supervisor_upgrade.py', 'upgrade_provision.py', 'upgrade_web_check.py')


class UpgradeError(RuntimeError):
    pass


def read_release_file(path, limit, *, owner=0):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1
                or info.st_mode & 0o022 or info.st_size > limit):
            raise UpgradeError('Use an intact release bundle in a private root-owned directory.')
        data = stream.read(limit + 1)
        if len(data) != info.st_size or os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns:
            raise UpgradeError('A release file changed while checking the bundle.')
        return data


def parse_release(data):
    def unique(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError('Duplicate release fields')
        return obj

    try:
        value = json.loads(data, object_pairs_hook=unique)
        if (not isinstance(value, dict) or value.keys() != {'format', 'candidate', 'approval', 'fingerprint'}
                or type(value['format']) is not int or value['format'] != 1
                or any(not isinstance(value[key], str) or not re.fullmatch(r'[0-9a-f]{40}', value[key])
                       or int(value[key], 16) == 0 for key in ('candidate', 'approval'))
                or not isinstance(value['fingerprint'], str)
                or not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}', value['fingerprint'])):
            raise ValueError('Invalid release fields')
    except (ValueError, RecursionError):
        raise UpgradeError('Invalid upgrade release descriptor. Obtain a complete bundle from the maintainer.') from None
    return SimpleNamespace(candidate=value['candidate'], approval=value['approval'], fingerprint=value['fingerprint'])


def upgrade(host, release, confirm, say):
    plan = host.preflight()
    host.verify_web()
    say('This upgrades an existing Lighttpd reflector and enables browser-approved updates.\n'
        'Lighttpd, HTTPS and your reflector settings stay in place. The configuration supervisor\n'
        'must be monitor-only: configuration drafts will not be allowed to restart the service.\n'
        'The reflector will restart and disconnect users. Future software updates require your approval in Admin.\n'
        f'Release: {release.candidate}\nSigned approval: {release.approval}\nPublisher: {release.fingerprint}')
    if confirm('When the reflector is idle, type UPDATE to continue: ').strip() != 'UPDATE':
        say('Cancelled. Nothing was installed or restarted.')
        return False

    say('Preparing the local updater and checking the signed release…')
    host.provision()
    expected = {'candidate': release.candidate, 'approval': release.approval}
    if host.offer() != expected:
        raise UpgradeError('The signed channel no longer matches this release approval. No software was installed; obtain the current bundle.')
    if plan is not None:
        say('Preparing the existing configuration supervisor for monitor-only use…')
        host.migrate(plan)
    say('Building and validating the release before restarting the reflector…')
    installed = host.bootstrap(**expected)
    if (not isinstance(installed, dict) or type(installed.get('format')) is not int
            or installed['format'] != 1 or installed.get('phase') != 'updated'
            or installed.get('mode') != 'manual' or installed.get('installed') != release.candidate
            or any(installed.get(key) != val for key, val in expected.items())):
        raise UpgradeError('The installation result could not be verified. The update timer was not enabled; do not rerun blindly.')
    try:
        host.verify_web()
    except UpgradeError as exc:
        raise UpgradeError(f'The release is installed, but the dashboard check failed: {exc} '
                           'The update timer was not enabled; do not rerun the installer.') from None
    try:
        host.enable_manual_timer()
    except UpgradeError as exc:
        raise UpgradeError(f'The release is installed, but the manual update timer was not verified: {exc} '
                           'Do not rerun the installer.') from None
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        raise UpgradeError('The release is installed, but the manual update timer could not be verified; do not rerun the installer.') from None
    say('Upgrade verified. Refresh the dashboard, sign in, and open Admin → Maintenance → Software update.\n'
        'The timer only checks for updates; installation requires your approval (manual mode).')
    return True


def trust_bundle(root):
    install = root / 'installer'
    for path in (install, root, *root.parents):
        s = path.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o022:
            raise UpgradeError('Extract the maintainer-verified bundle into a private root-owned directory, not /tmp.')
    for name in FILES:
        read_release_file(install / name, 1024 * 1024)
    read_release_file(root / 'upgrade-existing.py', 1024 * 1024)
    sys.dont_write_bytecode = True
    sys.pycache_prefix = '/dev/null'
    sys.path.insert(0, str(install))


class NativeHost:
    def __init__(self, root, release):
        self.root = root
        self.release = release
        self.publisher = root / 'upgrade-publisher.pub'
        self.provisioning = importlib.import_module('upgrade_provision')
        self.supervisor = importlib.import_module('legacy_supervisor_upgrade')
        self.worker = importlib.import_module('approved_updates')
        self.web_check = importlib.import_module('upgrade_web_check')

    def verify_web(self):
        try:
            self.web_check.verify()
        except self.web_check.Refused as exc:
            raise UpgradeError(str(exc)) from None

    def preflight(self):
        try:
            self.provisioning.preflight(self.root)
            self.assert_updater_idle()
            read_release_file(self.publisher, 4096)
            self.worker.public_key(self.publisher, expected_fingerprint=self.release.fingerprint)
            return self.supervisor.prepare()
        except (self.provisioning.Refused, self.worker.Blocked, self.supervisor.Refused) as exc:
            raise UpgradeError(str(exc)) from None

    def provision(self):
        try:
            self.assert_updater_idle()
            self.provisioning.provision(self.root)
            self.systemctl('daemon-reload')
            self.assert_updater_contract()
        except self.provisioning.Refused as exc:
            raise UpgradeError(str(exc)) from None

    def worker_command(self, command, *arguments):
        result = subprocess.run([PYTHON, '-I', '-B', WORKER, command,
                                 '--signing-key', str(self.publisher),
                                 '--expected-fingerprint', self.release.fingerprint, *arguments],
                                # The worker bounds its individual phases and owns
                                # recovery. Do not kill it on a wrapper deadline.
                                stdin=subprocess.DEVNULL, capture_output=True, env=ENV)
        if result.returncode:
            if command == 'offer-lighttpd':
                raise UpgradeError('Could not verify the signed release. No reflector or supervisor software was changed.')
            raise UpgradeError('The software installer stopped. Update checks were not enabled; preserve recovery files and do not rerun blindly.')
        try:
            value = json.loads(result.stdout)
        except (ValueError, RecursionError):
            raise UpgradeError('The updater did not return a verified installation or offer result.') from None
        return value

    def offer(self):
        return self.worker_command('offer-lighttpd')

    def migrate(self, plan):
        try:
            self.supervisor.run(plan)
        except self.supervisor.Refused as exc:
            raise UpgradeError(str(exc)) from None

    def bootstrap(self, candidate, approval):
        self.assert_updater_contract()
        return self.worker_command('bootstrap-lighttpd', '--candidate', candidate,
                                   '--approval', approval, '--confirm', 'INSTALL VERIFIED LIGHTTPD')

    @staticmethod
    def systemctl(*args, check=True):
        return subprocess.run([SYSTEMCTL, '--system', *args], check=check,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=45, env=ENV)

    def unit_fields(self, unit, keys, *, allow_absent=False):
        result = self.systemctl('show', '--all', '--property=' + ','.join(keys), unit, check=False)
        fields = {}
        for line in result.stdout.decode('utf-8').splitlines():
            key, separator, value = line.partition('=')
            if not separator or key not in keys or key in fields:
                raise UpgradeError('Could not verify the update timer unit and worker service.')
            fields[key] = value
        if (allow_absent and result.returncode in (0, 1) and fields.get('LoadState') == 'not-found'
                and fields.get('ActiveState') == 'inactive' and not fields.get('UnitFileState')
                and fields.get('Job', '') in ('', '0')):
            return None
        if result.returncode:
            raise UpgradeError('Could not verify the update timer unit and worker service.')
        return fields

    def assert_updater_idle(self, *, allow_absent=True):
        keys = ('LoadState', 'ActiveState', 'UnitFileState', 'Job')
        for unit, expected in ((TIMER, 'disabled'), (SERVICE, 'static')):
            fields = self.unit_fields(unit, keys, allow_absent=allow_absent)
            if fields is None and allow_absent:
                continue
            if (not fields or fields.get('LoadState') != 'loaded' or fields.get('ActiveState') != 'inactive'
                    or fields.get('Job', '') not in ('', '0') or fields.get('UnitFileState') != expected):
                raise UpgradeError('An existing update timer or service is enabled, running, or unexpected. '
                                   'No updater state will be overwritten.')

    def assert_updater_contract(self):
        self.assert_updater_idle(allow_absent=False)
        empty = ('DropInPaths', 'SourcePath', 'OnFailure', 'OnSuccess', 'OnFailureOf', 'OnSuccessOf', 'PartOf', 'ConsistsOf',
                 'BindsTo', 'BoundBy', 'Requisite', 'RequisiteOf', 'RequiredBy', 'Upholds', 'UpheldBy',
                 'PropagatesStopTo', 'StopPropagatedFrom', 'JoinsNamespaceOf')
        common_before = {'shutdown.target'}
        common_after = {'sysinit.target'}
        for unit, exact, edges in (
                (TIMER, {'Triggers': SERVICE, 'TriggeredBy': ''},
                 {'Wants': set(), 'Requires': {'sysinit.target'}, 'WantedBy': set(),
                  'After': common_after | {'time-set.target', 'time-sync.target'},
                  'Before': common_before | {'timers.target', SERVICE}}),
                (SERVICE, {'Triggers': '', 'Type': 'oneshot', 'User': 'root',
                           'Group': 'root', 'KillMode': 'control-group', 'RemainAfterExit': 'no'},
                 {'Wants': {'network-online.target'}, 'Requires': {'sysinit.target', 'system.slice'},
                  'WantedBy': set(), 'Before': common_before,
                  # The manager can garbage-collect the inactive timer between
                  # queries. Require its forward Triggers edge above, and
                  # reject any foreign reverse trigger when reading the worker.
                  'TriggeredBy': {TIMER},
                  'After': common_after | {'network-online.target', 'basic.target', 'system.slice',
                                            'systemd-journald.socket', TIMER}})):
            exact.update(dict.fromkeys(empty, ''), FragmentPath='/etc/systemd/system/' + unit,
                         LoadState='loaded', NeedDaemonReload='no', Transient='no',
                         DefaultDependencies='yes', FailureAction='none', SuccessAction='none',
                         StartLimitAction='none', JobTimeoutAction='none')
            edges.update(Conflicts=common_before, ConflictedBy=common_before)
            fields = self.unit_fields(unit, (*exact, *edges))
            if (not fields or any(fields.get(key) != val for key, val in exact.items())
                    or any(key not in fields or set(fields[key].split()) - allowed for key, allowed in edges.items())):
                raise UpgradeError('The loaded update timer unit or worker service differs from the verified bundle.')
        importlib.import_module('maintenance')._unit_commands(SERVICE, [PYTHON, '-I', '-B', WORKER, 'run'])

    def enable_manual_timer(self):
        self.assert_updater_contract()
        self.provisioning.preflight(self.root)
        state = self.worker.State()
        if not state.open():
            raise UpgradeError('Manual update enrollment is missing.')
        native = importlib.import_module('approved_update_lighttpd')
        key = self.worker.public_key(self.publisher, expected_fingerprint=self.release.fingerprint)
        with state.lock('worker.lock', nonblocking=True), state.lock('request.lock'):
            worker = self.worker.Worker(state, None, None)
            worker.require_no_bootstrap()
            policy, status, floor = worker.policy(), worker.previous_status(), worker.approval_floor()
            if (not policy or policy['mode'] != 'manual' or policy['layout'] != self.worker.LIGHTTPD
                    or policy['installed'] != self.release.candidate or policy['signing_key'] != key
                    or not status or status['phase'] != 'updated' or status['mode'] != 'manual'
                    or (status['installed'], status['candidate'], status['approval']) !=
                    (self.release.candidate, self.release.candidate, self.release.approval)
                    or not floor or floor['approval'] != self.release.approval or worker.attempt() is not None
                    or state.read('request.json', tolerate_invalid=True)[1] is not None
                    or native.receipt_for_revision(self.release.candidate) != policy['receipt']):
                raise UpgradeError('The exact manual-mode enrollment or installed receipt changed.')
            self._activate_timer()

    def _activate_timer(self):
        enable_attempted = False
        try:
            self.systemctl('start', TIMER)
            self.systemctl('is-active', '--quiet', TIMER)
            enable_attempted = True
            self.systemctl('enable', '--no-reload', TIMER)
            self.systemctl('is-enabled', '--quiet', TIMER)
        except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
            try:
                try:
                    self.systemctl('stop', TIMER)
                finally:
                    if enable_attempted:
                        self.systemctl('disable', '--no-reload', TIMER)
            except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
                raise UpgradeError('Timer activation failed and its cleanup could not be confirmed.') from None
            raise


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    if not sys.flags.isolated or not sys.flags.dont_write_bytecode:
        print('Start the trusted bundle with /usr/bin/python3 -I -B upgrade-existing.py.', file=sys.stderr)
        return 1
    if os.geteuid() != 0 or not Path('/run/systemd/system').is_dir():
        print('This upgrade needs an administrator on the existing systemd reflector.', file=sys.stderr)
        return 1
    if not sys.stdin.isatty():
        print('Run this upgrade in an interactive terminal so you can approve the restart.', file=sys.stderr)
        return 1
    root = Path(os.path.abspath(__file__)).parent
    os.umask(0o077)
    try:
        trust_bundle(root)
        release = parse_release(read_release_file(root / 'upgrade-release.json', 4096))
        upgrade(NativeHost(root, release), release, input, lambda text: print(text, flush=True))
    except UpgradeError as exc:
        print(f'Upgrade stopped: {exc}', file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, ImportError, EOFError, KeyboardInterrupt, subprocess.SubprocessError):
        print('Upgrade stopped: a local prerequisite or maintenance step was not verified. '
              'Do not rerun after an interrupted install; ask the maintainer to inspect the host.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
