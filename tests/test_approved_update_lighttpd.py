"""Root-owned scratch fixtures with simulated systemd; run with unshare -Ur."""
from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'installer'))
import approved_update_lighttpd as legacy
import approved_update_transaction as tx
import approved_updates as au
import maintenance as m
import wizard as w
from test_approved_updates import signed_repo


@unittest.skipUnless(os.geteuid() == 0, 'root ownership requires unshare -Ur')
class LighttpdTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.callback(os.umask, os.umask(0o077))
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        cwd = Path.cwd()
        os.chdir(self.root)
        self.stack.callback(os.chdir, cwd)
        safe_parents = m.safe_parents
        self.stack.enter_context(patch.object(m, 'safe_parents',
                                              side_effect=lambda p: safe_parents(p.relative_to(self.root))))
        for module, name, path in ((w, 'DATA', 'usr/local/etc/urfd-ng'),
                                   (w, 'STATE', 'var/lib/urf-config-supervisor'),
                                   (w, 'BIN', 'usr/local/bin/urfd-ng'),
                                   (legacy, 'WEB', 'var/www/html/urf'),
                                   (legacy, 'PROC', 'proc')):
            self.stack.enter_context(patch.object(module, name, self.root / path))
        self.stack.enter_context(patch.object(m, 'MANIFEST', w.STATE / 'install-manifest.json'))
        self.ini = w.DATA / 'urfd.ini'
        self.lock = w.DATA / 'urfd.ini.transaction.lock'
        self.policy = w.STATE / 'health-policy.json'
        self.health = w.STATE / 'health.json'
        self.record = w.STATE / 'approved-update-lighttpd-receipt.json'
        self.put(self.ini, b'[DHT]\nEnable=false\n[Credentials]\nBackend=ini\n', 0o600)
        self.put(self.policy, b'{"activation_allowed":false}', 0o600)
        self.put(w.BIN, b'old daemonic bytes', 0o755)
        self.fragment = self.root / 'etc/systemd/system/urfd-ng.service'
        self.fragment_data = (f'[Unit]\nDescription=Existing reflector\nAfter=network-online.target\n'
                              f'Wants=network-online.target\n[Service]\nType=simple\n'
                              f'ExecStart={w.BIN} {self.ini}\nRestart=on-failure\nRestartSec=3\n'
                              f'UMask=0077\n[Install]\nWantedBy=multi-user.target\n').encode()
        self.unit_overrides = {}
        self.other = {
            legacy.WEB / 'operator.js': b'unrelated file inside dashboard',
            legacy.WEB.parent / 'index.html': b'unrelated website',
            self.root / 'etc/lighttpd/lighttpd.conf': b'custom routing and proxy',
            self.root / 'etc/lighttpd/site.pem': b'synthetic certificate fixture',
            self.fragment: self.fragment_data,
            self.root / 'etc/systemd/system/lighttpd.service': b'existing web unit',
            self.root / 'etc/systemd/system/urf-config-supervisor.service': b'existing monitor unit',
            self.root / 'usr/local/sbin/urf-config-supervisor': b'existing monitor',
            w.STATE / 'activation-engine.py': b'existing engine',
            self.ini: self.ini.read_bytes(),
            self.policy: self.policy.read_bytes(),
        }
        for p, data in self.other.items():
            self.put(p, data, 0o600)
        for name in tx.DASHBOARD:
            self.put(legacy.WEB / name, b'old ' + name.encode(), 0o644)
        self.pids = {'urfd-ng.service': 42, 'lighttpd.service': 43, 'urf-config-supervisor.service': 44}
        self.commands = []
        self.reflector_process()
        real_run = subprocess.run

        def run(argv, **kwargs):
            if argv[0] == '/usr/bin/systemctl':
                return self.systemd(argv, **kwargs)
            return real_run(argv, **kwargs)

        self.stack.enter_context(patch.object(legacy.subprocess, 'run', side_effect=run))
        self.worker_fd = self.stack.enter_context((self.root / 'worker.lock').open('wb')).fileno()
        self.build = self.stack.enter_context(patch.object(tx.sandbox, 'build', return_value=(w.BIN.read_bytes(), b'checker')))
        self.check = self.stack.enter_context(patch.object(tx.sandbox, 'check'))
        self.tree, self.candidate = self.checkout('a', b'old ')

    def put(self, path, data, mode):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)

    def reflector_process(self):
        pid = self.pids['urfd-ng.service']
        process = legacy.PROC / str(pid)
        self.put(process / 'cmdline', os.fsencode(w.BIN) + b'\0' + os.fsencode(self.ini) + b'\0', 0o400)
        (process / 'exe').symlink_to(w.BIN)
        self.put(self.health, json.dumps({'pid': pid, 'healthy': True, 'activation_enabled': False,
                                         'mode': 'distribution-review-monitor', 'timestamp': time.time()}).encode(), 0o600)

    def systemd(self, argv, **_):
        action = argv[2]
        if action == 'show':
            unit = argv[-1]
            pid = self.pids.get(unit, 0)
            props = {'Id': unit, 'LoadState': 'loaded' if unit in self.pids else 'not-found',
                     'ActiveState': 'active' if pid else 'inactive', 'SubState': 'running' if pid else 'dead',
                     'MainPID': str(pid), 'InvocationID': f'{pid:032x}',
                     'ControlPID': '0', 'ControlGroup': '/system.slice/' + unit if pid else '', 'Job': '0',
                     'NeedDaemonReload': 'no', 'StopWhenUnneeded': 'no'}
            if unit == legacy.REFLECTOR:
                start = (f'{{ path={w.BIN} ; argv[]={w.BIN} {self.ini} ; {{flags}} ; '
                         'start_time=[n/a] ; stop_time=[n/a] ; pid=42 ; code=(null) ; status=0/0 }')
                props.update({'ExecStart': start.replace('{flags}', 'ignore_errors=no'),
                              'ExecStartEx': start.replace('{flags}', 'flags='),
                              'FragmentPath': str(self.fragment), 'Type': 'simple', 'Transient': 'no',
                              'Restart': 'on-failure', 'KillMode': 'control-group',
                              'FailureAction': 'none', 'SuccessAction': 'none', 'StartLimitAction': 'none',
                              'Requires': 'system.slice sysinit.target', 'Wants': 'network-online.target',
                              'WantedBy': 'multi-user.target', 'Conflicts': 'shutdown.target'})
                props.update(self.unit_overrides)
            keys = argv[argv.index('--property') + 1].split(',')
            # systemctl show --all omits unconfigured Exec hook arrays.
            return subprocess.CompletedProcess(argv, 0, stdout=''.join(
                f'{k}={props.get(k, "")}\n' for k in keys if not k.startswith('Exec') or props.get(k)))
        self.assertEqual(argv[-1], 'urfd-ng.service')
        self.assertIn('--job-mode=ignore-dependencies', argv)
        self.commands.append(action)
        if action == 'stop':
            self.pids['urfd-ng.service'] = 0
        elif action == 'start':
            self.pids['urfd-ng.service'] = 45 + len(self.commands)
            self.reflector_process()
        else:
            self.fail(f'Unexpected systemd action: {action}')
        return subprocess.CompletedProcess(argv, 0)

    def checkout(self, rev, prefix):
        tree = self.root / ('checkout-' + rev)
        data = {tx.DASHBOARD_PREFIX + name: prefix + name.encode() for name in tx.DASHBOARD}
        data.update({tx.REFLECTOR_PREFIX + 'Makefile': b'dummy', tx.BUILD_CONFIG: b'build options'})
        entries = {}
        for name, value in data.items():
            self.put(tree / name, value, 0o600)
            head = f'blob {len(value)}\0'.encode()
            entries[name] = (False, hashlib.sha1(head + value, usedforsecurity=False).hexdigest().encode())
        return tree, SimpleNamespace(sha=rev * 40, entries=entries)

    def adopt(self):
        return legacy.adopt(self.tree, self.worker_fd, self.candidate, confirm='ADOPT VERIFIED LIGHTTPD')

    def test_verified_adoption_records_exact_revision_without_native_install(self):
        with self.assertRaises(legacy.Refused):
            legacy.receipt(create_lock=True)
        self.assertFalse(self.lock.exists())
        receipt = self.adopt()
        self.assertEqual(receipt, hashlib.sha256(self.record.read_bytes()).hexdigest())
        self.assertEqual(legacy.receipt(), receipt)
        self.assertEqual(legacy.receipt_for_revision(self.candidate.sha), receipt)
        for mistyped in ('b' * 40, None):
            with self.assertRaises(legacy.Refused):
                legacy.receipt_for_revision(mistyped)
        self.assertEqual(self.record.stat().st_mode & 0o777, 0o600)
        self.assertFalse(m.MANIFEST.exists())
        self.assertEqual(self.commands, [])
        self.assertEqual({p: p.read_bytes() for p in self.other}, self.other)

    def test_unknown_binary_cannot_be_labeled_as_supplied_revision(self):
        self.build.return_value = (b'externally different binary', b'checker')
        with self.assertRaises(legacy.Refused):
            self.adopt()
        self.assertFalse(self.record.exists())
        self.assertEqual(self.commands, [])
        self.assertEqual(w.BIN.read_bytes(), b'old daemonic bytes')

    def test_explicit_confirm_required_before_any_work(self):
        with self.assertRaises(legacy.Refused):
            legacy.adopt(self.tree, self.worker_fd, self.candidate, confirm='')
        self.build.assert_not_called()
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.record.exists())

    def prepare_update(self):
        self.expected = self.adopt()
        self.original = self.managed()
        self.tree, self.candidate = self.checkout('b', b'new ')
        self.build.reset_mock()
        self.check.reset_mock()
        self.build.return_value = (b'new daemonic bytes', b'new checker')

    def managed(self):
        return {p: p.read_bytes() for p in (w.BIN, self.record, *(legacy.WEB / name for name in tx.DASHBOARD))}

    def apply(self, **kwargs):
        return legacy.apply(self.tree, self.worker_fd, self.candidate, self.expected, **kwargs)

    def prepare_bootstrap(self):
        self.tree, self.candidate = self.checkout('b', b'new ')
        self.build.return_value = (b'new daemonic bytes', b'new checker')
        fcntl.flock(self.worker_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def bootstrap(self, confirm: str | None = 'INSTALL VERIFIED LIGHTTPD', **kwargs):
        return legacy.bootstrap(self.tree, self.worker_fd, self.candidate, confirm=confirm, **kwargs)

    def test_loaded_exec_start_must_match_even_with_correct_running_process(self):
        self.prepare_bootstrap()
        extended = self.systemd(['/usr/bin/systemctl', '--system', 'show', '--all', '--property',
                                 'ExecStartEx', legacy.REFLECTOR]).stdout.strip().partition('=')[2]
        for overrides in ({'ExecStart': '{ path=/usr/bin/false ; argv[]=/usr/bin/false }'},
                          {'ExecStartEx': '{ path=/usr/bin/wrapper ; argv[]=/usr/bin/wrapper }'},
                          {'ExecStartEx': extended.replace('flags=', 'flags=fully-privileged')}):
            with self.subTest(overrides=overrides):
                self.unit_overrides = overrides
                with self.assertRaises(legacy.Refused):
                    self.bootstrap()
                self.assertEqual(self.commands, [])

    def test_loaded_activation_stop_and_failure_edges_refuse_before_stop(self):
        self.prepare_bootstrap()
        for prop in ('Wants', 'Requires', 'Requisite', 'BindsTo', 'PartOf', 'WantedBy', 'OnFailure',
                     'OnSuccess', 'Triggers', 'TriggeredBy', 'PropagatesStopTo', 'StopPropagatedFrom'):
            with self.subTest(prop=prop):
                self.unit_overrides = {prop: 'other.service'}
                with self.assertRaises(legacy.Refused):
                    self.bootstrap()
                self.assertEqual(self.commands, [])
        self.unit_overrides = {'StartLimitAction': 'reboot'}
        with self.assertRaises(legacy.Refused):
            self.bootstrap()
        self.assertEqual(self.commands, [])

    def test_configured_exec_hooks_are_not_treated_as_omitted(self):
        self.prepare_bootstrap()
        for hook in ('ExecCondition', 'ExecStartPre', 'ExecStartPost', 'ExecStop', 'ExecStopPost', 'ExecReload'):
            with self.subTest(hook=hook):
                self.unit_overrides = {hook: '{ path=/usr/bin/true ; argv[]=/usr/bin/true }'}
                with self.assertRaisesRegex(legacy.Refused, 'loaded systemd lifecycle'):
                    self.bootstrap()
                self.assertEqual(self.commands, [])

    def test_fragment_cannot_be_writable_or_symlinked(self):
        self.prepare_bootstrap()
        self.fragment.chmod(0o664)
        with self.assertRaises(legacy.Refused):
            self.bootstrap()
        self.fragment.rename(self.fragment.with_suffix('.real'))
        self.fragment.symlink_to(self.fragment.with_suffix('.real'))
        with self.assertRaises(legacy.Refused):
            self.bootstrap()
        self.assertEqual(self.commands, [])

    def test_reflector_dropins_and_nonallowlisted_restart_side_effects_refuse(self):
        self.prepare_bootstrap()
        drop = self.fragment.parent / 'urfd-ng.service.d/compat.conf'
        self.put(drop, b'[Service]\nUMask=0077\n', 0o644)
        self.unit_overrides = {'DropInPaths': str(drop)}
        with self.assertRaises(legacy.Refused):
            self.bootstrap()
        self.unit_overrides.clear()
        self.put(self.fragment, self.fragment_data + b'\n[Service]\nRuntimeDirectory=managed-elsewhere\n', 0o644)
        with self.assertRaises(legacy.Refused):
            self.bootstrap()
        self.assertEqual(self.commands, [])

    def test_bootstrap_refuses_optional_features_not_supported_by_native_build(self):
        self.prepare_bootstrap()
        for ini in (b'[DHT] # compatibility guard\r\n  Enable = True # built-out\r\n',
                    b'[Names]\nBootstrap=legacy.example.test\n',
                    b'[Credentials]\nBackend = sqlite\n', b'[Plugins]\nLoad = /some/plugin.so\n'):
            with self.subTest(ini=ini):
                self.put(self.ini, ini, 0o600)
                with self.assertRaises(legacy.Refused):
                    self.bootstrap()
                self.assertEqual(self.commands, [])
                self.assertEqual(w.BIN.read_bytes(), b'old daemonic bytes')

    def test_native_build_allows_explicitly_disabled_dht_with_old_bootstrap_field(self):
        self.prepare_bootstrap()
        self.put(self.ini, b'[Names]\nBootstrap=legacy.example.test\n[DHT]\nEnable = false # retained\n', 0o600)
        self.bootstrap()
        self.assertEqual(self.commands, ['stop', 'start'])

    def test_simple_loopback_fixture_without_restart_policy_is_supported(self):
        self.prepare_bootstrap()
        fragment = (f'[Service]\nType=simple\nExecStart={w.BIN} {self.ini}\nUMask=0077\n'
                    'IPAddressDeny=any\nIPAddressAllow=127.0.0.1/32\n').encode()
        self.put(self.fragment, fragment, 0o644)
        self.unit_overrides = {'Restart': 'no', 'Wants': '', 'WantedBy': ''}
        self.bootstrap()
        self.assertEqual(self.commands, ['stop', 'start'])
        self.assertEqual(self.fragment.read_bytes(), fragment)

    def test_bootstrap_checkpoints_backup_under_lock_before_first_stop(self):
        self.prepare_bootstrap()
        original = legacy._read_artifacts()
        checkpoint = []

        def record(name, digest):
            self.assertEqual(self.commands, [])
            self.assertFalse(self.record.exists())
            self.assertRegex(name, r'^approved-update-lighttpd-backup-[a-z0-9_]{8}$')
            self.assertRegex(digest, r'^[0-9a-f]{64}$')
            with self.assertRaises(BlockingIOError), m.locked(create=False):
                self.fail('callback did not hold native lock')
            backup = w.STATE / name
            self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
            self.assertEqual({p.name: p.read_bytes() for p in backup.iterdir()},
                             {asset.replace('/', '!'): data for asset, data in original.items()})
            checkpoint.extend((name, digest))
            raise RuntimeError('durable journal write refused')

        with self.assertRaisesRegex(RuntimeError, 'durable journal write refused'):
            self.bootstrap(backup_ready=record)
        self.assertEqual(self.commands, [])
        self.assertFalse(self.record.exists())
        self.assertEqual(legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint), 'restored')

        w.BIN.write_bytes(b'different baseline')
        with self.assertRaises(legacy.Refused):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint)

    def test_bootstrap_recovery_checks_healthy_candidate_and_preserves_host(self):
        self.prepare_bootstrap()
        checkpoint = []
        receipt = self.bootstrap(backup_ready=lambda *args: checkpoint.extend(args))
        before = self.managed()
        commands = self.commands[:]
        self.assertEqual(legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint), receipt)
        self.assertEqual(self.managed(), before)
        self.assertEqual(self.commands, commands)

        with m.locked(create=False), self.assertRaisesRegex(legacy.Refused, 'busy'):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint)
        for revision, name, digest in (('c' * 40, *checkpoint), (self.candidate.sha, '../' + checkpoint[0], checkpoint[1]),
                                       (self.candidate.sha, checkpoint[0], '0' * 64)):
            with self.subTest(revision=revision, name=name, digest=digest), self.assertRaises(legacy.Refused):
                legacy.inspect_bootstrap_recovery(revision, name, digest)

        status = json.loads(self.health.read_bytes())
        status['timestamp'] -= 60
        self.health.write_text(json.dumps(status))
        with self.assertRaisesRegex(legacy.Refused, 'health'):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint)
        self.assertEqual(self.commands, commands)

    def test_bootstrap_recovery_rejects_coherent_but_unexpected_receipt(self):
        self.prepare_bootstrap()
        checkpoint = []
        self.bootstrap(backup_ready=lambda *args: checkpoint.extend(args))
        w.BIN.write_bytes(b'not the authorized build')
        forged = legacy._encode(self.candidate.sha, legacy._read_artifacts())
        self.put(self.record, forged, 0o600)
        with self.assertRaises(legacy.Refused):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint)
        self.assertEqual(self.record.read_bytes(), forged)
        self.assertEqual(self.commands, ['stop', 'start'])

    def test_bootstrap_recovery_rejects_changed_backup_and_operator_data(self):
        self.prepare_bootstrap()
        checkpoint = []
        self.bootstrap(backup_ready=lambda *args: checkpoint.extend(args))
        backup = w.STATE / checkpoint[0]
        (backup / 'untracked').touch(mode=0o600)
        with self.assertRaises(legacy.Refused):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint)
        (backup / 'untracked').unlink()
        (backup / 'urfd-ng').write_bytes(b'tampered backup')
        with self.assertRaises(legacy.Refused):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint)
        (backup / 'urfd-ng').write_bytes(b'old daemonic bytes')
        with self.ini.open('ab') as stream:
            stream.write(b'# changed since bootstrap\n')
        with self.assertRaises(legacy.Refused):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint)
        self.assertEqual(self.commands, ['stop', 'start'])

    def test_precheckpoint_recovery_requires_existing_lock_and_healthy_unreceipted_host(self):
        self.prepare_bootstrap()
        with self.assertRaises(legacy.Refused):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, None, None)
        self.assertFalse(self.lock.exists())
        with m.locked(create=True):
            pass
        self.assertEqual(legacy.inspect_bootstrap_recovery(self.candidate.sha, None, None), 'restored')
        with self.assertRaises(legacy.Refused):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, None, '0' * 64)
        status = json.loads(self.health.read_bytes())
        self.put(self.health, json.dumps(status | {'healthy': False}).encode(), 0o600)
        with self.assertRaisesRegex(legacy.Refused, 'health'):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, None, None)
        self.put(self.health, json.dumps(status).encode(), 0o600)
        self.put(self.record, legacy._encode(self.candidate.sha, legacy._read_artifacts()), 0o600)
        with self.assertRaises(legacy.Refused):
            legacy.inspect_bootstrap_recovery(self.candidate.sha, None, None)
        self.assertEqual(self.commands, [])

    def test_signed_worker_bootstraps_and_updates_lighttpd_with_config_preserved(self):
        repo, public, git, _, anchor, _ = signed_repo(self.root)

        def approve(revision, tag):
            files = sorted((name, header.split()[0]) for header, name in
                           (line.split('\t', 1) for line in git('ls-tree', '-r', revision).splitlines()))
            inventory = hashlib.sha256(b'urfd-ng-approved-source-v1\0' + struct.pack('>I', len(files)))
            for name, mode in files:
                data = (repo / name).read_bytes()
                inventory.update(struct.pack('>I', len(name)) + name.encode('ascii') + mode.encode('ascii')
                                 + struct.pack('>Q', len(data)) + data)
            git('tag', '-s', '-m', f'Source-SHA256: {inventory.hexdigest()}', tag, revision)

        entries = tuple(self.candidate.entries)
        for name in entries:
            self.put(repo / name, (self.tree / name).read_bytes(), 0o600)
        git('add', '--', *entries)
        git('commit', '-qm', 'First Lighttpd bundle')
        first = git('rev-parse', 'HEAD')
        approve(first, 'urf-update-1')
        self.build.return_value = (b'first reflector', b'fixture checker')
        state = au.State(w.STATE / 'approved-update', verify_ancestors=False)
        worker = au.Worker(state, au.GitSource(repo.as_uri(), protocol='file'), au.Native(tx),
                           lighttpd=au.Native(legacy))
        pin = au.public_key(public)
        offer = worker.bootstrap_lighttpd(anchor, pin)
        self.assertEqual(offer['candidate'], first)
        self.assertIsNone(worker.policy())
        self.assertEqual(self.commands, [])
        bootstrapped = worker.bootstrap_lighttpd(anchor, pin, first, offer['approval'])
        self.assertEqual(bootstrapped['installed'], first)
        self.assertEqual(w.BIN.read_bytes(), b'first reflector')
        self.assertEqual(worker.policy()['receipt'], legacy.receipt_for_revision(first))
        self.assertEqual(worker.poll(apply=True)['phase'], 'idle')

        self.put(repo / 'source/dashboard/js/admin.js', b'second Admin', 0o600)
        git('add', '--', 'source/dashboard/js/admin.js')
        git('commit', '-qm', 'Second Lighttpd bundle')
        second = git('rev-parse', 'HEAD')
        approve(second, 'urf-update-2')
        self.build.return_value = (b'second reflector', b'fixture checker')
        offer = worker.poll(apply=True)
        self.assertEqual((offer['phase'], offer['candidate']), ('available', second))
        with state.lock('request.lock'):
            state.write('request.json', {'format': 1, 'candidate': second, 'approval': offer['approval']})
        result = worker.poll(apply=True)
        self.assertEqual((result['phase'], result['installed']), ('updated', second))
        self.assertEqual(worker.policy()['receipt'], legacy.receipt_for_revision(second))
        self.assertEqual(w.BIN.read_bytes(), b'second reflector')
        self.assertEqual((legacy.WEB / 'js/admin.js').read_bytes(), b'second Admin')
        self.assertEqual(self.commands, ['stop', 'start', 'stop', 'start'])
        self.assertFalse(m.MANIFEST.exists())
        self.assertEqual({p: p.read_bytes() for p in self.other}, self.other)

    def test_bootstrap_installs_exact_candidate_without_adopting_arbitrary_old_bytes(self):
        self.prepare_bootstrap()
        with self.assertRaises(legacy.Refused):
            self.adopt()
        with self.assertRaises(legacy.Refused):
            legacy.receipt_for_revision(self.candidate.sha, create_lock=True)
        result = self.bootstrap()
        self.assertEqual(result, hashlib.sha256(self.record.read_bytes()).hexdigest())
        self.assertEqual(legacy.receipt_for_revision(self.candidate.sha), result)
        self.assertEqual(w.BIN.read_bytes(), self.build.return_value[0])
        for name in tx.DASHBOARD:
            self.assertEqual((legacy.WEB / name).read_bytes(), (self.tree / tx.DASHBOARD_PREFIX / name).read_bytes())
        self.assertEqual({p: p.read_bytes() for p in self.other}, self.other)
        self.assertFalse(m.MANIFEST.exists())
        self.assertEqual(self.commands, ['stop', 'start'])
        self.assertEqual(self.pids['lighttpd.service'], 43)
        self.assertEqual(self.pids['urf-config-supervisor.service'], 44)
        self.check.assert_called_once_with(b'new checker', self.ini.read_bytes())

    def test_bootstrap_requires_distinct_authorization_before_work(self):
        self.prepare_bootstrap()
        for confirm in ('ADOPT VERIFIED LIGHTTPD', '', None, 'INSTALL VERIFIED LIGHTTPD '):
            with self.subTest(confirm=confirm), self.assertRaises(legacy.Refused):
                self.bootstrap(confirm)
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.record.exists())
        self.build.assert_not_called()
        self.assertEqual(self.commands, [])

    def test_bootstrap_does_not_replace_existing_receipt(self):
        self.prepare_bootstrap()
        self.put(self.record, b'unknown receipt', 0o600)
        with self.assertRaisesRegex(legacy.Refused, 'receipt already exists'):
            self.bootstrap()
        self.assertEqual(self.record.read_bytes(), b'unknown receipt')
        self.build.assert_not_called()
        self.assertEqual(self.commands, [])

    def test_bootstrap_refuses_old_artifact_bytes_changed_during_build(self):
        self.prepare_bootstrap()

        def edit(_):
            with m.locked(create=False):
                self.put(w.BIN, b'different old binary', 0o755)
            return self.build.return_value

        self.build.side_effect = edit
        with self.assertRaisesRegex(legacy.Refused, 'changed during build'):
            self.bootstrap()
        self.assertEqual(w.BIN.read_bytes(), b'different old binary')
        self.assertFalse(self.record.exists())
        self.check.assert_not_called()
        self.assertEqual(self.commands, [])

    def test_bootstrap_restores_unreceipted_software_when_candidate_cannot_start(self):
        self.prepare_bootstrap()
        original = legacy._read_artifacts()
        checkpoint = []
        systemd = self.systemd

        def failed_start(argv, **kwargs):
            if argv[2] == 'start' and self.commands == ['stop']:
                self.commands.append('start')
                self.assertFalse(self.record.exists())
                self.assertEqual(w.BIN.read_bytes(), self.build.return_value[0])
                return subprocess.CompletedProcess(argv, 1)
            return systemd(argv, **kwargs)

        with patch.object(legacy.subprocess, 'run', side_effect=failed_start):
            with self.assertRaisesRegex(RuntimeError, 'previous software restored') as caught:
                self.bootstrap(backup_ready=lambda *args: checkpoint.extend(args))
        self.assertNotIsInstance(caught.exception, legacy.Refused)
        self.assertEqual(legacy._read_artifacts(), original)
        self.assertFalse(self.record.exists())
        self.assertEqual(self.commands, ['stop', 'start', 'stop', 'start'])
        self.assertTrue(json.loads(self.health.read_bytes())['healthy'])
        self.assertEqual(legacy.inspect_bootstrap_recovery(self.candidate.sha, *checkpoint), 'restored')
        self.assertEqual(self.commands, ['stop', 'start', 'stop', 'start'])

    def test_bootstrap_rolls_back_to_absence_after_receipt_publication_failure(self):
        self.prepare_bootstrap()
        original = legacy._read_artifacts()
        sync = legacy._sync
        failed = False

        def interrupted_publish(directory):
            nonlocal failed
            if directory == w.STATE and self.record.exists() and not failed:
                failed = True
                self.assertEqual(self.commands, ['stop', 'start'])
                raise OSError('injected sync failure after linking receipt')
            return sync(directory)

        with patch.object(legacy, '_sync', side_effect=interrupted_publish):
            with self.assertRaisesRegex(RuntimeError, 'previous software restored') as caught:
                self.bootstrap()
        self.assertTrue(failed)
        self.assertNotIsInstance(caught.exception, legacy.Refused)
        self.assertEqual(legacy._read_artifacts(), original)
        self.assertFalse(self.record.exists())
        with self.assertRaises(legacy.Refused):
            legacy.receipt_for_revision(self.candidate.sha)
        self.assertEqual({p: p.read_bytes() for p in self.other}, self.other)
        self.assertEqual(self.commands, ['stop', 'start', 'stop', 'start'])
        backup, = w.STATE.glob('approved-update-lighttpd-backup-*')
        self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.name: p.read_bytes() for p in backup.iterdir()},
                         {name.replace('/', '!'): data for name, data in original.items()})

    def test_bootstrap_does_not_publish_for_a_changed_running_process(self):
        self.prepare_bootstrap()
        original = legacy._read_artifacts()
        atomic = m.atomic

        def change_process(path, data, mode, **kwargs):
            if path.name == 'pending-receipt.json':
                # The candidate did become healthy, but was then replaced by a
                # different process before the receipt could be published.
                self.pids['urfd-ng.service'] += 1
                self.reflector_process()
            return atomic(path, data, mode, **kwargs)

        with (patch.object(m, 'atomic', side_effect=change_process),
              patch.object(legacy, '_publish_once', wraps=legacy._publish_once) as publish):
            with self.assertRaisesRegex(RuntimeError, 'previous software restored'):
                self.bootstrap()
            publish.assert_not_called()
        self.assertFalse(self.record.exists())
        self.assertEqual(legacy._read_artifacts(), original)

    def test_bootstrap_preserves_an_unexpected_receipt_racing_publication(self):
        self.prepare_bootstrap()
        original = legacy._read_artifacts()
        atomic = m.atomic

        def record_race(path, data, mode, **kwargs):
            if path.name == 'pending-receipt.json':
                # Even identical receipt bytes do not prove we published it.
                self.put(self.record, data, 0o600)
            return atomic(path, data, mode, **kwargs)

        with patch.object(m, 'atomic', side_effect=record_race):
            with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive') as caught:
                self.bootstrap()
        self.assertNotIsInstance(caught.exception, legacy.Refused)
        self.assertEqual(json.loads(self.record.read_bytes())['revision'], self.candidate.sha)
        self.assertNotEqual(legacy._read_artifacts(), original)
        self.assertEqual(w.BIN.read_bytes(), self.build.return_value[0])
        self.assertEqual(self.commands, ['stop', 'start', 'stop'])
        self.assertTrue(list(w.STATE.glob('approved-update-lighttpd-backup-*')))

    def test_bootstrap_leaves_artifacts_untouched_if_rollback_cannot_stop(self):
        self.prepare_bootstrap()
        systemd = self.systemd

        def failed_stop(argv, **kwargs):
            if argv[2] == 'stop' and self.commands == ['stop', 'start']:
                self.commands.append('stop')
                return subprocess.CompletedProcess(argv, 1)
            result = systemd(argv, **kwargs)
            if self.commands == ['stop', 'start'] and argv[2] == 'start':
                # A wrong process executable must not pass the health gate.
                exe = legacy.PROC / str(self.pids['urfd-ng.service']) / 'exe'
                exe.unlink()
                exe.symlink_to(self.ini)
            return result

        with (patch.object(legacy.subprocess, 'run', side_effect=failed_stop),
              patch.object(legacy.time, 'monotonic', side_effect=[0, 91])):
            with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
                self.bootstrap()
        self.assertFalse(self.record.exists())
        self.assertEqual(w.BIN.read_bytes(), self.build.return_value[0])
        self.assertEqual(self.commands, ['stop', 'start', 'stop'])
        backup, = w.STATE.glob('approved-update-lighttpd-backup-*')
        self.assertEqual((backup / 'urfd-ng').read_bytes(), b'old daemonic bytes')

    def test_bootstrap_preserves_artifact_drift_detected_after_first_stop(self):
        self.prepare_bootstrap()
        systemd = self.systemd

        def edit_during_stop(argv, **kwargs):
            result = systemd(argv, **kwargs)
            if argv[2] == 'stop' and self.commands == ['stop']:
                self.put(w.BIN, b'different old binary', 0o755)
            return result

        with patch.object(legacy.subprocess, 'run', side_effect=edit_during_stop):
            with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
                self.bootstrap()
        self.assertFalse(self.record.exists())
        self.assertEqual(w.BIN.read_bytes(), b'different old binary')
        self.assertNotIn('start', self.commands)
        backup, = w.STATE.glob('approved-update-lighttpd-backup-*')
        self.assertEqual((backup / 'urfd-ng').read_bytes(), b'old daemonic bytes')

    def test_bootstrap_refuses_to_swap_if_loaded_unit_changes_during_stop(self):
        self.prepare_bootstrap()
        original = legacy._read_artifacts()
        systemd = self.systemd

        def drift(argv, **kwargs):
            result = systemd(argv, **kwargs)
            if argv[2] == 'stop':
                self.unit_overrides['OnFailure'] = 'unrelated.service'
            return result

        with patch.object(legacy.subprocess, 'run', side_effect=drift):
            with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
                self.bootstrap()
        self.assertEqual(self.commands, ['stop'])
        self.assertEqual(legacy._read_artifacts(), original)
        self.assertFalse(self.record.exists())

    def test_apply_changes_only_matching_artifacts_and_restarts_only_reflector(self):
        self.prepare_update()
        result = self.apply()
        self.assertEqual(result, hashlib.sha256(self.record.read_bytes()).hexdigest())
        self.assertEqual(legacy.receipt_for_revision(self.candidate.sha), result)
        self.assertNotEqual(result, self.expected)
        self.assertEqual(w.BIN.read_bytes(), self.build.return_value[0])
        for name in tx.DASHBOARD:
            self.assertEqual((legacy.WEB / name).read_bytes(), (self.tree / tx.DASHBOARD_PREFIX / name).read_bytes())
        self.assertEqual({p: p.read_bytes() for p in self.other}, self.other)
        self.assertFalse(m.MANIFEST.exists())
        self.assertEqual(self.commands, ['stop', 'start'])
        self.assertEqual(self.pids['lighttpd.service'], 43)
        self.assertEqual(self.pids['urf-config-supervisor.service'], 44)

    def test_post_start_external_edit_refuses_restoration_and_restart(self):
        self.prepare_update()
        systemd = self.systemd
        changed = legacy.WEB / 'js/admin.js'

        def tamper(argv, **kwargs):
            result = systemd(argv, **kwargs)
            if self.commands == ['stop', 'start'] and argv[2] == 'start':
                changed.write_bytes(b'wrong installed bytes')
            return result

        with patch.object(legacy.subprocess, 'run', side_effect=tamper):
            with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive') as caught:
                self.apply()
        self.assertNotIsInstance(caught.exception, legacy.Refused)
        self.assertEqual(changed.read_bytes(), b'wrong installed bytes')
        self.assertEqual(w.BIN.read_bytes(), self.build.return_value[0])
        self.assertEqual(self.record.read_bytes(), self.original[self.record])
        self.assertEqual(self.commands, ['stop', 'start', 'stop'])
        self.assertTrue(list(w.STATE.glob('approved-update-lighttpd-backup-*')))

    def test_update_checkpoints_actual_backup_and_both_receipts_before_first_stop(self):
        self.prepare_update()
        checkpoints = []

        def prepared(name, digest, intended):
            self.assertEqual(self.commands, [])
            self.assertEqual(self.managed(), self.original)
            with self.assertRaises(BlockingIOError), m.locked(create=False):
                self.fail('callback did not hold native lock')
            snapshot = w.STATE / name
            self.assertEqual(snapshot.stat().st_mode & 0o777, 0o700)
            self.assertEqual((snapshot / 'receipt.json').read_bytes(), self.original[self.record])
            self.assertEqual((snapshot / 'urfd-ng').read_bytes(), self.original[w.BIN])
            index = legacy._inventory_path(name).read_bytes()
            self.assertEqual(digest, hashlib.sha256(index).hexdigest())
            self.assertEqual(json.loads(index)['prior_receipt'], self.expected)
            self.assertEqual(json.loads(index)['candidate_receipt'], intended)
            checkpoints.append((intended, name, digest))
            raise RuntimeError('could not persist checkpoint')

        with self.assertRaisesRegex(RuntimeError, 'could not persist checkpoint'):
            self.apply(on_prepared=prepared)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.managed(), self.original)
        self.assertEqual(legacy.inspect_update_recovery('a' * 40, self.expected, *checkpoints[0]), self.expected)
        with self.assertRaises(legacy.Refused):
            legacy.inspect_update_recovery(self.candidate.sha, self.expected, *checkpoints[0])

    def test_update_recovery_checks_selected_revision_running_health_and_inventory(self):
        self.prepare_update()
        checkpoints = []
        installed = self.apply(on_prepared=lambda name, digest, intended: checkpoints.append((intended, name, digest)))
        intended, name, digest = checkpoints[0]
        self.assertEqual(installed, intended)
        before = self.managed()

        def inspect(revision=self.candidate.sha, prior=self.expected, wanted=intended, backup=name, sha=digest):
            return legacy.inspect_update_recovery(revision, prior, wanted, backup, sha)

        self.assertEqual(inspect(), installed)
        with m.locked(create=False), self.assertRaisesRegex(legacy.Refused, 'busy'):
            inspect()
        for overrides in ({'revision': 'a' * 40}, {'wanted': '0' * 64}, {'prior': '1' * 64},
                          {'backup': '../' + name}, {'sha': '0' * 64}, {'sha': None}):
            with self.subTest(overrides=overrides), self.assertRaises(legacy.Refused):
                inspect(**overrides)
        for file in ('receipt.json', 'js!admin.js', 'urfd-ng'):
            path = w.STATE / name / file
            data = path.read_bytes()
            path.write_bytes(b'backup edited')
            with self.assertRaises(legacy.Refused):
                inspect()
            path.write_bytes(data)
        status = json.loads(self.health.read_bytes())
        self.health.write_text(json.dumps(status | {'timestamp': status['timestamp'] - 60}))
        with self.assertRaisesRegex(legacy.Refused, 'health'):
            inspect()
        self.health.write_text(json.dumps(status))
        exe = legacy.PROC / str(self.pids[legacy.REFLECTOR]) / 'exe'
        different_inode = self.root / 'different-reflector'
        self.put(different_inode, w.BIN.read_bytes(), 0o755)
        exe.unlink()
        exe.symlink_to(different_inode)
        with self.assertRaises(legacy.Refused):
            inspect()
        exe.unlink()
        exe.symlink_to(w.BIN)
        self.ini.write_bytes(self.other[self.ini] + b'\n# changed after checkpoint\n')
        with self.assertRaises(legacy.Refused):
            inspect()
        self.assertEqual(self.managed(), before)
        self.assertEqual(self.commands, ['stop', 'start'])

    def test_update_precheckpoint_recovery_needs_healthy_exact_prior_revision_and_receipt(self):
        self.prepare_update()
        inspect = legacy.inspect_update_recovery
        self.assertEqual(inspect('a' * 40, self.expected, None, None, None), self.expected)
        for revision, receipt, intended in ((self.candidate.sha, self.expected, None),
                                            ('a' * 40, '0' * 64, None),
                                            ('a' * 40, self.expected, '0' * 64)):
            with self.subTest(revision=revision, receipt=receipt, intended=intended), self.assertRaises(legacy.Refused):
                inspect(revision, receipt, intended, None, None)
        self.health.unlink()
        with self.assertRaisesRegex(legacy.Refused, 'health'):
            inspect('a' * 40, self.expected, None, None, None)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.managed(), self.original)

    def test_inactive_unit_with_remaining_process_group_or_job_is_not_quiescent(self):
        systemd = self.systemd
        self.prepare_update()
        for field in ({'ControlPID': '70'}, {'ControlGroup': '/system.slice/urfd-ng.service'},
                      {'Job': '42'}, {'SubState': 'stop-sigterm'}):
            with self.subTest(field=field):
                self.commands.clear()
                self.pids[legacy.REFLECTOR] = 42
                self.unit_overrides.clear()

                def incomplete_stop(argv, **kwargs):
                    result = systemd(argv, **kwargs)
                    if argv[2] == 'stop':
                        self.unit_overrides = field.copy()
                    return result

                with (patch.object(legacy.subprocess, 'run', side_effect=incomplete_stop),
                      self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive')):
                    self.apply()
                self.assertNotIn('start', self.commands)
                self.assertEqual(self.managed(), self.original)

    def test_service_job_between_renames_blocks_further_replacements_and_restart(self):
        self.prepare_update()
        replace = os.replace
        writes = []

        def enqueue(src, dest, *args, **kwargs):
            result = replace(src, dest, *args, **kwargs)
            if dest in self.original:
                writes.append(dest)
                self.unit_overrides['Job'] = '42'
            return result

        with (patch.object(legacy.os, 'replace', side_effect=enqueue),
              self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive')):
            self.apply()
        self.assertEqual(len(writes), 1)
        self.assertNotIn('start', self.commands)
        self.assertEqual({p: p.read_bytes() for p in self.original if p not in writes},
                         {p: data for p, data in self.original.items() if p not in writes})

    def test_systemctl_show_may_omit_an_empty_job_property(self):
        self.prepare_update()
        systemd = self.systemd

        def omit_empty_job(argv, **kwargs):
            result = systemd(argv, **kwargs)
            if argv[2] == 'show' and argv[-1] == legacy.REFLECTOR:
                result.stdout = result.stdout.replace('Job=0\n', '')
            return result

        with patch.object(legacy.subprocess, 'run', side_effect=omit_empty_job):
            receipt = self.apply()
        self.assertEqual(receipt, legacy.receipt_for_revision(self.candidate.sha))
        self.assertEqual(self.commands, ['stop', 'start'])

    def test_supervisor_journal_between_renames_blocks_further_replacements_and_restart(self):
        self.prepare_update()
        replace = os.replace
        writes = []
        journal = w.STATE / 'transaction.json'

        def activate(src, dest, *args, **kwargs):
            result = replace(src, dest, *args, **kwargs)
            if dest in self.original:
                writes.append(dest)
                self.put(journal, b'{}', 0o600)
            return result

        with (patch.object(legacy.os, 'replace', side_effect=activate),
              self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive')):
            self.apply()
        self.assertEqual(len(writes), 1)
        self.assertNotIn('start', self.commands)
        self.assertTrue(journal.exists())

    def test_failed_rename_does_not_restore_unwritten_drift(self):
        self.prepare_update()
        replace = os.replace
        unwritten = legacy.WEB / 'js/dashboard.js'
        writes = []

        def interrupted_rename(src, dest, *args, **kwargs):
            if dest in self.original:
                writes.append(dest)
                if len(writes) == 2:
                    self.put(unwritten, b'not written by updater', 0o644)
                    raise OSError('injected rename failure')
            return replace(src, dest, *args, **kwargs)

        with (patch.object(legacy.os, 'replace', side_effect=interrupted_rename),
              self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive')):
            self.apply()
        self.assertEqual(len(writes), 2)
        self.assertNotIn('start', self.commands)
        self.assertEqual(unwritten.read_bytes(), b'not written by updater')

    def test_reacquires_real_native_flock_after_build(self):
        self.prepare_update()

        def contend(_):
            fd = self.stack.enter_context(self.lock.open('r+b'))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.build.return_value

        self.build.side_effect = contend
        with self.assertRaisesRegex(legacy.Refused, 'busy'):
            self.apply()
        self.build.assert_called_once()
        self.check.assert_not_called()
        self.assertEqual(self.commands, [])
        self.assertEqual(self.managed(), self.original)

    def test_changed_checkout_blob_is_refused_before_build(self):
        self.prepare_update()
        (self.tree / tx.DASHBOARD_PREFIX / 'js/admin.js').write_bytes(b'tampered checkout')
        with self.assertRaisesRegex(legacy.Refused, 'verified Git tree'):
            self.apply()
        self.build.assert_not_called()
        self.assertEqual(self.commands, [])
        self.assertEqual(self.managed(), self.original)

    def test_draft_is_refused_before_build(self):
        self.prepare_update()
        self.put(Path(str(self.ini) + '.general-draft.json'), b'{}', 0o600)
        with self.assertRaises(legacy.Refused):
            self.apply()
        self.build.assert_not_called()
        self.assertEqual(self.commands, [])
        self.assertEqual(self.managed(), self.original)

    def test_stale_health_refuses_before_any_native_writes(self):
        self.prepare_update()
        status = json.loads(self.health.read_bytes())
        status['timestamp'] -= 60
        self.health.write_text(json.dumps(status))
        with self.assertRaisesRegex(legacy.Refused, 'health'):
            self.apply()
        self.assertEqual(self.commands, [])
        self.assertEqual(self.managed(), self.original)

    def test_adoption_does_not_clobber_a_receipt_appearing_at_publication(self):
        atomic = m.atomic

        def record_race(path, data, mode):
            if path == self.record or path.name == 'pending-receipt.json':
                self.put(self.record, b'independent receipt from a noncooperating writer', 0o600)
            return atomic(path, data, mode)

        with patch.object(m, 'atomic', side_effect=record_race):
            with self.assertRaises(RuntimeError):
                self.adopt()
        self.assertEqual(self.record.read_bytes(), b'independent receipt from a noncooperating writer')
        self.assertEqual(self.commands, [])

    def test_symlinked_dashboard_target_never_overwrites_unrelated_file(self):
        self.prepare_update()
        victim = legacy.WEB / 'operator.js'
        asset = legacy.WEB / 'js/admin.js'
        asset.unlink()
        asset.symlink_to(victim)
        with self.assertRaises(legacy.Refused):
            self.apply()
        self.assertEqual(victim.read_bytes(), self.other[victim])
        self.assertTrue(asset.is_symlink())
        self.assertEqual(self.commands, [])

    def test_receipt_write_failure_after_replace_restores_old_receipt(self):
        self.prepare_update()
        sync = m.fsync_dir
        failed = False
        checkpoints = []

        def interrupted_publish(directory):
            nonlocal failed
            if directory == w.STATE and not failed and self.record.read_bytes() != self.original[self.record]:
                failed = True
                raise OSError('injected directory sync failure after replace')
            return sync(directory)

        with patch.object(m, 'fsync_dir', side_effect=interrupted_publish):
            with self.assertRaisesRegex(RuntimeError, 'previous software restored') as caught:
                self.apply(on_prepared=lambda name, digest, intended: checkpoints.append((intended, name, digest)))
        self.assertTrue(failed)
        self.assertNotIsInstance(caught.exception, legacy.Refused)
        self.assertEqual(self.managed(), self.original)
        self.assertEqual(self.commands, ['stop', 'start', 'stop', 'start'])
        self.assertEqual(legacy.inspect_update_recovery('a' * 40, self.expected, *checkpoints[0]), self.expected)

    def test_lost_quiescence_during_rollback_prevents_later_restores(self):
        self.prepare_update()
        replace = os.replace
        systemd = self.systemd
        restored = []

        def failed_start(argv, **kwargs):
            if argv[2] == 'start' and self.commands == ['stop']:
                self.commands.append('start')
                return subprocess.CompletedProcess(argv, 1)
            return systemd(argv, **kwargs)

        def start_job(src, dest, *args, **kwargs):
            result = replace(src, dest, *args, **kwargs)
            if dest in self.original and self.commands == ['stop', 'start', 'stop']:
                restored.append(dest)
                self.unit_overrides['ControlPID'] = '53'
            return result

        with (patch.object(legacy.os, 'replace', side_effect=start_job),
              patch.object(legacy.subprocess, 'run', side_effect=failed_start),
              self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive')):
            self.apply()
        self.assertEqual(len(restored), 1)
        self.assertEqual(self.commands, ['stop', 'start', 'stop'])
        self.assertEqual(restored[0].read_bytes(), self.original[restored[0]])
        self.assertNotEqual(self.managed(), self.original)

    def test_identical_receipt_on_new_inode_after_rename_is_not_updater_owned(self):
        self.prepare_update()
        sync = m.fsync_dir
        outside = self.record.with_suffix('.outside')
        foreign = []

        def replace_receipt(directory):
            data = self.record.read_bytes()
            if directory == w.STATE and not foreign and data != self.original[self.record]:
                self.put(outside, data, 0o600)
                foreign.append(outside.stat().st_ino)
                outside.replace(self.record)
                raise OSError('injected directory sync failure after external replacement')
            return sync(directory)

        with (patch.object(m, 'fsync_dir', side_effect=replace_receipt),
              self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive')):
            self.apply()
        self.assertEqual(self.record.stat().st_ino, foreign[0])
        self.assertEqual(json.loads(self.record.read_bytes())['revision'], self.candidate.sha)
        self.assertEqual(w.BIN.read_bytes(), self.build.return_value[0])
        self.assertEqual(self.commands, ['stop', 'start', 'stop'])

    def test_new_pid_with_pre_restart_health_timestamp_is_not_accepted(self):
        self.prepare_update()
        systemd = self.systemd
        previous_timestamp = json.loads(self.health.read_bytes())['timestamp']

        def stale(argv, **kwargs):
            result = systemd(argv, **kwargs)
            if self.commands == ['stop', 'start'] and argv[2] == 'start':
                state = json.loads(self.health.read_bytes())
                state['timestamp'] = previous_timestamp
                self.health.write_text(json.dumps(state))
            return result

        with (patch.object(legacy.subprocess, 'run', side_effect=stale),
              patch.object(legacy.time, 'monotonic', side_effect=[0, 91, 91, 91])):
            with self.assertRaisesRegex(RuntimeError, 'previous software restored'):
                self.apply()
        self.assertEqual(self.managed(), self.original)
        self.assertEqual(self.commands, ['stop', 'start', 'stop', 'start'])

    def test_simple_start_waits_for_exec_and_then_fresh_monitor_health(self):
        self.prepare_update()
        systemd = self.systemd
        stale = self.health.read_bytes()
        waits = []
        fresh = []

        def delayed_exec(argv, **kwargs):
            if argv[2] == 'start' and self.commands == ['stop']:
                self.commands.append('start')
                self.pids[legacy.REFLECTOR] = 47
                # Simulate exec replacing cmdline later even under a user
                # namespace that cannot override scratch file permissions.
                self.put(legacy.PROC / '47/cmdline', b'pre-exec\0', 0o600)
                return subprocess.CompletedProcess(argv, 0)
            return systemd(argv, **kwargs)

        def tick(_):
            waits.append(self.commands[:])
            self.assertEqual(self.commands, ['stop', 'start'])
            self.assertEqual(self.record.read_bytes(), self.original[self.record])
            if len(waits) == 1:
                self.reflector_process()
                fresh.append(self.health.read_bytes())
                self.health.write_bytes(stale)
            else:
                self.health.write_bytes(fresh.pop())

        with (patch.object(legacy.subprocess, 'run', side_effect=delayed_exec),
              patch.object(legacy.time, 'sleep', side_effect=tick)):
            receipt = self.apply()
        self.assertEqual(receipt, legacy.receipt_for_revision(self.candidate.sha))
        self.assertEqual(waits, [['stop', 'start'], ['stop', 'start']])

    def test_simple_start_refuses_even_allowed_unit_contract_drift_without_waiting(self):
        self.prepare_update()
        systemd = self.systemd

        def change_restart(argv, **kwargs):
            result = systemd(argv, **kwargs)
            if argv[2] == 'start' and self.commands == ['stop', 'start']:
                self.fragment.write_bytes(self.fragment_data.replace(b'Restart=on-failure', b'Restart=no'))
                self.unit_overrides['Restart'] = 'no'
            return result

        with (patch.object(legacy.subprocess, 'run', side_effect=change_restart),
              patch.object(legacy.time, 'sleep') as sleep,
              self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive')):
            self.apply()
        sleep.assert_not_called()
        self.assertEqual(self.commands, ['stop', 'start'])
        self.assertEqual(self.record.read_bytes(), self.original[self.record])
