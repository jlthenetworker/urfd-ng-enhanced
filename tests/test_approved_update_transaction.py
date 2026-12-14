"""Isolated native transaction tests; run privileged cases with unshare -Ur."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from contextlib import ExitStack
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'installer'))
import approved_updates as au
import approved_update_transaction as tx
import maintenance as m
import wizard as w
from approved_update_fixture import approve_fixture
from test_approved_updates import signed_repo

REAL_HEALTH = m.health


@unittest.skipUnless(os.geteuid() == 0, 'root ownership requires unshare -Ur')
class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.callback(os.umask, os.umask(0o077))
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = self.root.resolve()
        # The outer host dirs are unmapped in unshare -Ur. Verify the real
        # ownership/mode of every fixture ancestor through its synthetic root.
        cwd = Path.cwd()
        os.chdir(self.root)
        self.stack.callback(os.chdir, cwd)
        safe_parents = m.safe_parents
        self.stack.enter_context(patch.object(m, 'safe_parents',
                                              side_effect=lambda p: safe_parents(p.relative_to(self.root))))
        for name, path in {'DATA': 'etc', 'STATE': 'state', 'WEB': 'web', 'BIN': 'bin/urfd',
                           'CHECK': 'bin/check', 'SUP': 'bin/sup', 'NGCONF': 'nginx.conf',
                           'UNITDIR': 'units'}.items():
            self.stack.enter_context(patch.object(w, name, self.root / path))
        self.stack.enter_context(patch.object(w.tls, 'HOOK', self.root / 'hook'))
        self.stack.enter_context(patch.object(m, 'MANIFEST', w.STATE / 'install-manifest.json'))
        self.tree = self.root / 'checkout'
        self.tree.mkdir(mode=0o700)
        self.ini = w.DATA / 'urfd.ini'
        self.policy = w.STATE / 'health-policy.json'
        self.lock = w.DATA / 'urfd.ini.transaction.lock'
        self.put(self.ini, b'synthetic private data', 0o600)
        self.put(self.policy, b'{"activation_allowed":false}', 0o600)
        self.put(self.lock, b'', 0o600)
        self.files = tx.installed_files()
        for p, mode in self.files.items():
            self.put(p, b'old', mode)
        m.record(self.files)
        self.enrolled = m.MANIFEST.read_bytes()
        self.expected = hashlib.sha256(self.enrolled).hexdigest()
        self.original = {p: p.read_bytes() for p in (*self.files, self.ini, self.policy, m.MANIFEST)}
        names = set(tx.FIXED_SOURCE.values()) | {'source/config/urfd.mk', 'source/reflector/Makefile',
                                                 'update.sh', 'installer/maintenance.py', 'installer/wizard.py'}
        for name in names:
            self.put(self.tree / name, b'new ' + name.encode(), 0o600)
        self.candidate = SimpleNamespace(entries=dict.fromkeys(names))
        self.worker_fd = self.stack.enter_context((self.root / 'worker.lock').open('w')).fileno()
        self.build = self.stack.enter_context(patch.object(tx.sandbox, 'build', return_value=(b'new urfd', b'new checker')))
        self.check = self.stack.enter_context(patch.object(tx.sandbox, 'check'))
        self.services = self.stack.enter_context(patch.object(m, 'service'))
        self.health = self.stack.enter_context(patch.object(m, 'health'))
        self.stack.enter_context(patch.object(w, 'run'))

        self.unit_state = dict(LoadState='loaded', ActiveState='inactive', SubState='dead',
                               MainPID='0', ControlPID='0', Job='0', ControlGroup='')
        self.lifecycle = dict(NeedDaemonReload='no', Transient='no', Type='simple',
                              Restart='on-failure', KillMode='control-group', SendSIGKILL='yes',
                              DefaultDependencies='yes', RemainAfterExit='no', StopWhenUnneeded='no', DynamicUser='no',
                              FailureAction='none', SuccessAction='none', StartLimitAction='none', JobTimeoutAction='none',
                              Requires='sysinit.target', Conflicts='shutdown.target',
                              ConflictedBy='shutdown.target', WantedBy='multi-user.target')
        self.commands = {
            'urfd-ng.service': [str(w.BIN), str(self.ini)],
            'urf-review-web.service': ['/usr/sbin/nginx', '-c', str(w.NGCONF), '-g', 'daemon off;'],
            'urf-config-supervisor.service': [str(w.SUP)],
        }
        self.extra_commands = {}
        self.proc = self.root / 'proc'
        self.systemd = self.stack.enter_context(patch.object(m.subprocess, 'check_output',
                                                             side_effect=self.fake_systemd))

    def test_fresh_enrollment_refuses_replacement_manifest_and_locks_publication(self):
        from test_fresh_approved_updates import PIN, REVISION

        state = au.State(self.root / 'update', owner=0, verify_ancestors=False)
        worker = au.Worker(state, None, au.Native(tx))
        receipt = m.record(self.files, transaction=True)
        self.assertEqual(receipt, self.expected)
        self.put(w.BIN, b'replacement', self.files[w.BIN])
        replacement = m.record(self.files, transaction=True)
        self.assertEqual(tx.receipt(), replacement)  # Valid, but not the wizard's receipt.
        with self.assertRaisesRegex(au.Blocked, 'no longer matches'):
            worker.finish_fresh_enrollment(REVISION, PIN, self.fail, receipt=receipt)
        self.assertIsNone(worker.fresh_enrollment_record())
        self.assertIsNone(worker.policy())
        with self.assertRaises(au.Blocked):
            worker.finish_fresh_enrollment(REVISION, PIN, self.fail, resume=True)

        self.put(w.BIN, b'old', self.files[w.BIN])
        self.assertEqual(m.record(self.files, transaction=True), receipt)
        with m.locked(create=False), self.assertRaisesRegex(au.Blocked, 'transaction is busy'):
            worker.finish_fresh_enrollment(REVISION, PIN, self.fail, receipt=receipt)
        self.assertIsNone(worker.fresh_enrollment_record())
        state.write('fresh-enrollment.json', dict(format=1, installed=REVISION, receipt=receipt, signing_key=PIN))
        with self.assertRaisesRegex(au.Blocked, 'Invalid fresh enrollment record'):
            worker.finish_fresh_enrollment(REVISION, PIN, self.fail, resume=True)
        state.remove('fresh-enrollment.json')
        original_write = state.write

        def assert_locked():
            with self.assertRaises(BlockingIOError), m.locked(create=False):
                self.fail('Native lock released during enrollment')

        def write(name, value):
            assert_locked()
            original_write(name, value)

        with patch.object(state, 'write', side_effect=write):
            worker.finish_fresh_enrollment(REVISION, PIN, assert_locked, receipt=receipt)
        self.assertEqual(worker.policy()['receipt'], receipt)
        with m.locked(create=False):
            pass

    def fake_systemd(self, args, **_):
        if args[0] == '/usr/bin/busctl':
            unit = args[5].rsplit('/', 1)[1].replace('_2d', '-').replace('_2e', '.')
            argv = self.commands[unit]
            start = [[argv[0], argv, [], 0, 0, 0, 0, 0, 0, 0]]
            return '\n'.join(json.dumps({'type': 'a(sasasttttuii)', 'data':
                                             self.extra_commands.get(k, start if k == 'ExecStartEx' else [])})
                             for k in args[7:])
        unit = args[2]
        if '--value' in args and 'FragmentPath' in args:
            return str(w.UNITDIR / unit)
        if '--value' in args and 'DropInPaths' in args:
            return ''
        props = self.unit_state | self.lifecycle | {
            'Id': unit, 'FragmentPath': str(w.UNITDIR / unit),
            'Wants': {'urfd-ng.service': 'network-online.target',
                      'urf-config-supervisor.service': 'tmp.mount'}.get(unit, ''),
        }
        if 'InvocationID' in args:
            props.update(ActiveState='active', SubState='running', MainPID='42', InvocationID='1' * 32)
        return '\n'.join(f'{key}={props.get(key, "")}' for key in args[args.index('-p')+1::2])

    def put(self, path, data, mode):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)

    def apply(self, **kwargs):
        return tx.apply(self.tree, self.worker_fd, self.candidate, self.expected, **kwargs)

    def no_mutation(self, **changes):
        self.services.assert_not_called()
        self.assertFalse(list(w.STATE.glob('maintenance-backup-*')))
        paths = self.original | {m.MANIFEST: changes.get('manifest', self.enrolled)}
        self.assertEqual({p: p.read_bytes() for p in paths}, paths)

    def inspect(self, intended=None, backup=None, digest=None):
        executable = self.proc / '42' / 'exe'
        executable.parent.mkdir(parents=True, exist_ok=True)
        if not executable.is_symlink():
            executable.symlink_to(w.BIN)
        with patch.object(m, 'PROC', self.proc):
            return tx.inspect_update_recovery('a' * 40, self.expected, intended, backup, digest)

    def checkpoint(self, *, fail=False):
        result = []
        def capture(backup, digest, intended):
            result.extend((intended, backup, digest))
        if fail:
            self.health.side_effect = [None, RuntimeError('injected startup failure'), None]
            with self.assertRaisesRegex(RuntimeError, 'previous files restored and verified'):
                self.apply(on_prepared=capture)
            self.health.side_effect = None
        else:
            self.assertEqual(self.apply(on_prepared=capture), result[0])
        self.services.reset_mock()
        self.health.reset_mock()
        return result

    def test_recovery_before_checkpoint_verifies_exact_prior_receipt_under_flock(self):
        def check_health():
            with self.assertRaises(BlockingIOError):
                with m.locked(create=False):
                    self.fail('recovery health ran outside native flock')
        self.health.side_effect = check_health
        self.assertEqual(self.inspect(), self.expected)
        self.health.assert_called_once()
        self.no_mutation()

    def test_recovery_before_checkpoint_does_not_accept_another_healthy_receipt(self):
        self.checkpoint()
        with self.assertRaises(tx.Refused):
            self.inspect()
        self.services.assert_not_called()

    def test_recovery_returns_exact_installed_receipt_with_checkpoint(self):
        evidence = self.checkpoint()
        self.assertEqual(self.inspect(*evidence), evidence[0])
        self.services.assert_not_called()

    def test_recovery_returns_exact_prior_receipt_after_rollback(self):
        self.assertEqual(self.inspect(*self.checkpoint(fail=True)), self.expected)
        self.services.assert_not_called()

    def test_recovery_refuses_tampered_backup_or_inventory(self):
        intended, backup, digest = self.checkpoint()
        root = w.STATE / backup
        with self.assertRaises(tx.Refused):
            self.inspect(intended, backup, '0' * 64)
        (root / self.ini.relative_to('/')).write_bytes(b'changed private backup')
        with self.assertRaises(tx.Refused):
            self.inspect(intended, backup, digest)
        self.services.assert_not_called()

    def test_recovery_refuses_backup_renamed_to_another_valid_basename(self):
        intended, backup, digest = self.checkpoint()
        renamed = 'maintenance-backup-00000000' if not backup.endswith('00000000') else 'maintenance-backup-11111111'
        (w.STATE / backup).rename(w.STATE / renamed)
        with self.assertRaises(tx.Refused):
            self.inspect(intended, renamed, digest)
        self.services.assert_not_called()

    def test_recovery_refuses_incomplete_or_relabelled_checkpoint(self):
        intended, backup, digest = self.checkpoint()
        for proof in ((intended, None, digest), (intended, '../' + backup, digest),
                      ('0' * 64, backup, digest)):
            with self.subTest(proof=proof), self.assertRaises(tx.Refused):
                self.inspect(*proof)
        self.services.assert_not_called()

    def test_recovery_refuses_when_health_is_not_verified(self):
        self.health.side_effect = RuntimeError('unhealthy')
        with self.assertRaises(tx.Refused):
            self.inspect()
        self.no_mutation()

    def test_managed_health_refuses_truthy_nonboolean_monitor_result(self):
        current = time.time()
        self.put(w.STATE / 'health.json', json.dumps(dict(pid=42, healthy='yes', activation_enabled=False,
                 mode='distribution-review-monitor', timestamp=current)).encode(), 0o600)
        def systemd(args, **kwargs):
            if 'MainPID' in args:
                return '42\n' if '--value' in args else 'MainPID=42\n'
            return self.fake_systemd(args, **kwargs)
        self.systemd.side_effect = systemd
        with (patch.object(m.time, 'monotonic', side_effect=[0, 0, 91]), patch.object(m.time, 'sleep'),
              patch('urllib.request.urlopen') as stale_http,
              patch('http.client.HTTPConnection') as direct_http):
            stale_http.return_value.__enter__.return_value.status = 200
            stale_http.return_value.__enter__.return_value.read.return_value = b'js/admin.js'
            with self.assertRaisesRegex(RuntimeError, 'Startup health check failed'):
                REAL_HEALTH()
            direct_http.assert_not_called()

    def test_managed_health_requires_direct_loopback_dashboard_response(self):
        self.put(w.STATE / 'health.json', json.dumps(dict(pid=42, healthy=True, activation_enabled=False,
                 mode='distribution-review-monitor', timestamp=time.time())).encode(), 0o600)
        self.unit_state['MainPID'] = '42'
        with patch('http.client.HTTPConnection') as request:
            conn = request.return_value
            conn.getresponse.return_value.status = 200
            conn.getresponse.return_value.read.return_value = b'js/admin.js'
            REAL_HEALTH()
            request.assert_called_once_with('127.0.0.1', 8080, timeout=5)
            conn.request.assert_called_once_with('GET', '/')
            conn.close.assert_called_once()

    def test_recovery_refuses_when_running_reflector_is_not_the_installed_inode(self):
        saved = w.BIN.with_name('different')
        self.put(saved, self.original[w.BIN], 0o755)
        executable = self.proc / '42' / 'exe'
        executable.parent.mkdir(parents=True)
        executable.symlink_to(saved)
        with self.assertRaises(tx.Refused):
            self.inspect()
        self.no_mutation()

    def test_apply_refuses_indistinguishable_old_and_intended_receipts(self):
        for rel in tx.FIXED_SOURCE.values():
            (self.tree / rel).write_bytes(b'old')
        self.build.return_value = (b'old', b'old')
        with self.assertRaises(tx.Refused):
            self.apply()
        self.no_mutation()

    def test_needs_daemon_reload_refuses_even_with_expected_fragment_and_no_dropins(self):
        self.lifecycle['NeedDaemonReload'] = 'yes'
        with self.assertRaises(tx.Refused):
            self.apply()
        self.no_mutation()

    def test_missing_need_daemon_reload_property_refuses(self):
        self.lifecycle.pop('NeedDaemonReload')
        with self.assertRaises(tx.Refused):
            self.apply()
        self.no_mutation()

    def test_loaded_nginx_argv_must_preserve_argument_boundaries(self):
        self.commands['urf-review-web.service'][-1:] = ['daemon', 'off;']
        with self.assertRaises(tx.Refused):
            self.apply()
        self.no_mutation()

    def test_loaded_stop_hook_refuses_before_service_actions(self):
        self.extra_commands['ExecStopEx'] = [['/usr/bin/false', ['/usr/bin/false'], [], 0, 0, 0, 0, 0, 0, 0]]
        with self.assertRaises(tx.Refused):
            self.apply()
        self.no_mutation()

    def test_stale_loaded_contract_while_stopping_blocks_start_and_rollback_stop(self):
        def stop(action, *_):
            if action == 'stop':
                self.lifecycle['NeedDaemonReload'] = 'yes'
        self.services.side_effect = stop
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
            self.apply()
        self.assertEqual({p: p.read_bytes() for p in self.original}, self.original)
        self.assertEqual([call.args[0] for call in self.services.call_args_list], ['stop'])

    def test_installs_exact_payload_and_returns_new_manifest_receipt(self):
        receipt = self.apply()
        self.assertNotEqual(receipt, self.expected)
        self.assertEqual(receipt, m.digest(m.MANIFEST))
        self.assertEqual(w.BIN.read_bytes(), b'new urfd')
        self.assertEqual(w.CHECK.read_bytes(), b'new checker')
        self.assertEqual((w.WEB / 'js/admin.js').read_bytes(), b'new source/dashboard/js/admin.js')
        self.check.assert_called_once_with(b'new checker', self.original[self.ini])
        for path in (self.ini, self.policy, w.NGCONF, *(w.UNITDIR / u for u in w.UNITS)):
            self.assertEqual(path.read_bytes(), self.original[path])
        m.verify(self.files)

    def test_signed_manual_request_updates_scratch_files_and_enrolled_receipt(self):
        repo, public, git, _, base, _ = signed_repo(self.root)
        for name in self.candidate.entries:
            self.put(repo / name, (self.tree / name).read_bytes(), 0o600)
        git('add', '--', *self.candidate.entries)
        git('commit', '-qm', 'Update fixture')
        tip = git('rev-parse', 'HEAD')
        approve_fixture(git, repo, 'urf-update-1', 'Fixture approval')
        tag = git('rev-parse', 'urf-update-1')
        state = au.State(self.root / 'channel', verify_ancestors=False)
        worker = au.Worker(state, au.GitSource(repo.as_uri(), protocol='file'), au.Native(tx))
        worker.configure(base, au.public_key(public), 'manual')
        self.assertEqual(worker.policy()['receipt'], self.expected)
        offer = worker.poll(apply=True)
        self.assertEqual((offer['phase'], offer['candidate'], offer['approval']), ('available', tip, tag),
                         worker.diagnostic)
        self.services.assert_not_called()
        with state.lock('request.lock'):
            state.write('request.json', {'format': 1, 'candidate': tip, 'approval': tag})
        result = worker.poll(apply=True)
        self.assertEqual((result['phase'], result['installed']), ('updated', tip), worker.diagnostic)
        self.assertIsNone(worker.attempt())
        self.assertEqual(worker.policy()['receipt'], m.digest(m.MANIFEST))
        self.assertNotEqual(worker.policy()['receipt'], self.expected)
        self.assertEqual((w.WEB / 'js/admin.js').read_bytes(), b'new source/dashboard/js/admin.js')
        self.assertEqual(self.ini.read_bytes(), self.original[self.ini])
        self.assertEqual(self.policy.read_bytes(), self.original[self.policy])
        m.verify(self.files)

    def test_changed_manifest_bytes_rejected_before_build(self):
        different = b' ' + self.enrolled
        m.MANIFEST.write_bytes(different)
        with self.assertRaises(tx.Refused):
            self.apply()
        self.build.assert_not_called()
        self.no_mutation(manifest=different)

    def test_changed_manifest_after_build_rejected_without_writes(self):
        different = b' ' + self.enrolled
        def replace(*_):
            with m.locked():
                m.MANIFEST.write_bytes(different)
            return b'urfd', b'check'
        self.build.side_effect = replace
        with self.assertRaises(tx.Refused):
            self.apply()
        self.check.assert_not_called()
        self.no_mutation(manifest=different)

    def test_real_flock_busy_after_build(self):
        def contend(*_):
            stream = self.stack.enter_context(self.lock.open('r+b'))
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return b'urfd', b'check'
        self.build.side_effect = contend
        with self.assertRaises(tx.Refused):
            self.apply()
        self.build.assert_called_once()
        self.check.assert_not_called()
        self.no_mutation()

    def test_missing_lock_is_not_created_by_apply(self):
        self.lock.unlink()
        with self.assertRaises(tx.Refused):
            self.apply()
        self.assertFalse(self.lock.exists())
        self.no_mutation()

    def test_supervisor_journal_appearing_during_build_blocks_commit(self):
        journal = w.STATE / 'transaction.json'

        def build(*_):
            journal.symlink_to('missing-target')
            return b'new urfd', b'new checker'

        self.build.side_effect = build
        with self.assertRaises(tx.Refused):
            self.apply()
        self.check.assert_not_called()
        self.assertTrue(journal.is_symlink())
        self.no_mutation()

    def test_indeterminate_supervisor_journal_lookup_under_flock_refuses(self):
        journal = w.STATE / 'transaction.json'
        lstat = Path.lstat
        looked_up = []

        def lookup(path, *args, **kwargs):
            if path == journal:
                with self.lock.open('r+b') as contender:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                looked_up.append(path)
                raise PermissionError('injected journal lookup failure')
            return lstat(path, *args, **kwargs)

        with patch.object(Path, 'lstat', lookup):
            with self.assertRaises(tx.Refused):
                self.apply()
        self.assertEqual(looked_up, [journal])
        self.build.assert_not_called()
        self.no_mutation()

    def test_enrollment_can_provision_missing_native_lock(self):
        self.lock.unlink()
        self.assertEqual(tx.receipt(create_lock=True), self.expected)
        m.safe(self.lock, 0o600)
        self.no_mutation()

    def test_publishes_verified_durable_snapshot_identity_before_service_actions(self):
        fsync = os.fsync
        synced = []
        prepared = []

        def trace_fsync(fd):
            fsync(fd)
            synced.append(Path(os.readlink(f'/proc/self/fd/{fd}')))

        def record_snapshot(backup_basename, backup_digest, new_receipt):
            self.services.assert_not_called()
            self.assertEqual({p: p.read_bytes() for p in self.original}, self.original)
            self.assertIsInstance(backup_basename, str)
            backup = w.STATE / backup_basename
            self.assertEqual(backup.parent, w.STATE)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
            inventory = backup / '.inventory.json'
            self.assertEqual(m.digest(inventory), backup_digest)
            value = json.loads(inventory.read_bytes())
            self.assertEqual(value['backup'], backup_basename)
            self.assertEqual(value['prior_receipt'], self.expected)
            self.assertEqual(value['intended_receipt'], new_receipt)
            self.assertTrue(any(p.parent == backup and p.name.startswith('..inventory.json.')
                                and backup in synced[i + 1:] for i, p in enumerate(synced)))
            for path, data in self.original.items():
                copy = backup / str(path).lstrip('/')
                self.assertEqual(copy.read_bytes(), data)
                self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
                for child in (copy, *copy.parents):
                    if child == w.STATE:
                        break
                    self.assertLess(synced.index(child), synced.index(child.parent))
            prepared.append(new_receipt)

        with patch.object(os, 'fsync', side_effect=trace_fsync):
            receipt = self.apply(on_prepared=record_snapshot)
        self.assertEqual(prepared, [receipt])

    def test_inventory_fsync_failure_prevents_checkpoint_and_service_actions(self):
        fsync = os.fsync
        failed = []
        def fail_sync(fd):
            path = Path(os.readlink(f'/proc/self/fd/{fd}'))
            if path.name.startswith('..inventory.json.'):
                failed.append(path)
                raise OSError('injected inventory fsync failure')
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_sync):
            with self.assertRaises(tx.Refused):
                self.apply(on_prepared=lambda *_: self.fail('unverified inventory checkpoint'))
        self.assertEqual(len(failed), 1)
        self.services.assert_not_called()
        self.assertEqual({p: p.read_bytes() for p in self.original}, self.original)

    def test_checkpoint_callback_cannot_leave_a_changed_backup_before_stop(self):
        def capture(backup, digest, intended):
            (w.STATE / backup / self.ini.relative_to('/')).write_bytes(b'changed private backup')
        with self.assertRaises(RuntimeError):
            self.apply(on_prepared=capture)
        self.services.assert_not_called()
        self.assertEqual({p: p.read_bytes() for p in self.original}, self.original)

    def test_snapshot_directory_fsync_failure_refuses_before_service_actions(self):
        fsync = os.fsync
        failed = []

        def fail_sync(fd):
            if Path(os.readlink(f'/proc/self/fd/{fd}')) == w.STATE:
                failed.append(w.STATE)
                raise OSError('injected backup parent fsync failure')
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_sync):
            with self.assertRaises(tx.Refused):
                self.apply()
        self.assertEqual(failed, [w.STATE])
        self.services.assert_not_called()
        self.assertEqual({p: p.read_bytes() for p in self.original}, self.original)

    def test_caught_startup_failure_restores_files_and_receipt(self):
        self.health.side_effect = [None, RuntimeError('injected startup failure'), None]
        with self.assertRaises(RuntimeError) as caught:
            self.apply()
        self.assertNotIsInstance(caught.exception, tx.Refused)
        self.assertEqual({p: p.read_bytes() for p in self.original}, self.original)
        self.assertTrue(list(w.STATE.glob('maintenance-backup-*')))
        m.verify(self.files)

    def test_rollback_does_not_write_if_stop_fails(self):
        self.health.side_effect = [None, RuntimeError('injected startup failure')]
        self.services.side_effect = [None, None, subprocess.TimeoutExpired('systemctl stop', 180)]
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
            self.apply()
        self.assertEqual(w.BIN.read_bytes(), b'new urfd')
        self.assertEqual(w.CHECK.read_bytes(), b'new checker')
        self.assertEqual(m.MANIFEST.read_bytes(), self.enrolled)
        self.assertEqual([call.args[0] for call in self.services.call_args_list], ['stop', 'start', 'stop'])

    def test_rollback_does_not_write_if_one_service_is_not_quiescent(self):
        self.health.side_effect = [None, RuntimeError('injected startup failure')]

        def systemd(args, **kwargs):
            result = self.fake_systemd(args, **kwargs)
            if (self.services.call_count == 3 and 'ActiveState' in args and w.UNITS[-1] in args):
                return result.replace('ControlPID=0', 'ControlPID=42')
            return result

        self.systemd.side_effect = systemd
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
            self.apply()
        self.assertEqual(w.BIN.read_bytes(), b'new urfd')
        self.assertEqual(w.CHECK.read_bytes(), b'new checker')
        self.assertEqual(m.MANIFEST.read_bytes(), self.enrolled)
        self.assertEqual([call.args[0] for call in self.services.call_args_list], ['stop', 'start', 'stop'])

    def test_rollback_refuses_a_dead_unit_with_a_surviving_control_group(self):
        def fail_start():
            self.unit_state['ControlGroup'] = '/system.slice/synthetic.service'
            raise RuntimeError('injected startup failure')

        health_calls = iter((lambda: None, fail_start, lambda: None))
        self.health.side_effect = lambda: next(health_calls)()
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
            self.apply()
        self.assertEqual(w.BIN.read_bytes(), b'new urfd')
        self.assertEqual(w.CHECK.read_bytes(), b'new checker')
        self.assertEqual([call.args[0] for call in self.services.call_args_list], ['stop', 'start', 'stop'])

    def test_missing_job_property_does_not_prove_quiescence(self):
        def systemd(args, **kwargs):
            value = self.fake_systemd(args, **kwargs)
            return '\n'.join(line for line in value.splitlines() if line != 'Job=0')
        self.systemd.side_effect = systemd
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
            self.apply()
        self.assertEqual(w.BIN.read_bytes(), b'old')
        self.assertNotIn('start', [call.args[0] for call in self.services.call_args_list])

    def test_change_while_stopping_preserves_operator_and_unit(self):
        unit = w.UNITDIR / w.UNITS[0]

        def stop(action, *_):
            if action == 'stop' and self.services.call_count == 1:
                self.ini.write_bytes(b'operator INI')
                unit.write_bytes(b'operator unit')

        self.services.side_effect = stop
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
            self.apply()
        expected = self.original | {self.ini: b'operator INI', unit: b'operator unit'}
        self.assertEqual({p: p.read_bytes() for p in expected}, expected)
        self.assertNotIn('start', [call.args[0] for call in self.services.call_args_list])

    def test_change_during_staging_blocks_first_replacement(self):
        fsync = os.fsync
        replaced = []
        replace = os.replace

        def concurrent_edit(fd):
            path = Path(os.readlink(f'/proc/self/fd/{fd}'))
            if path.parent == w.SUP.parent and path.name.startswith(f'.{w.SUP.name}.'):
                self.policy.write_bytes(b'{"activation_allowed":true}')
            fsync(fd)

        def track_replace(src, dst):
            if dst in self.original:
                replaced.append(dst)
            replace(src, dst)

        with (patch.object(os, 'fsync', side_effect=concurrent_edit),
              patch.object(os, 'replace', side_effect=track_replace)):
            with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
                self.apply()
        self.assertEqual(replaced, [])
        expected = self.original | {self.policy: b'{"activation_allowed":true}'}
        self.assertEqual({p: p.read_bytes() for p in expected}, expected)

    def test_post_start_tampering_preserves_unowned_bytes(self):
        unit = w.UNITDIR / w.UNITS[0]
        edited = {self.ini: b'operator INI', self.policy: b'operator policy',
                  unit: b'operator unit', w.BIN: b'not the artifact the worker installed'}

        def mutate():
            for path, data in edited.items():
                path.write_bytes(data)

        def during_start(action, *_):
            if action == 'start' and w.BIN.read_bytes() != b'old':
                mutate()

        self.services.side_effect = during_start
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive') as caught:
            self.apply()
        self.assertNotIsInstance(caught.exception, tx.Refused)
        expected = self.original | edited
        self.assertEqual({p: p.read_bytes() for p in expected}, expected)
        self.assertEqual([call.args[0] for call in self.services.call_args_list], ['stop', 'start', 'stop'])

    def test_identical_candidate_bytes_on_replaced_inode_are_not_owned(self):
        def replace_binary():
            replacement = w.BIN.with_name('operator-copy')
            self.put(replacement, w.BIN.read_bytes(), 0o755)
            replacement.rename(w.BIN)
            raise RuntimeError('injected startup failure')

        health_calls = iter((lambda: None, replace_binary))
        self.health.side_effect = lambda: next(health_calls)()
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
            self.apply()
        self.assertEqual(w.BIN.read_bytes(), b'new urfd')
        self.assertEqual(w.CHECK.read_bytes(), b'old')

    def test_rename_is_owned_even_when_its_directory_fsync_fails(self):
        fsync = os.fsync
        triggered = []

        def fail_first_artifact_sync(fd):
            if (not triggered and Path(os.readlink(f'/proc/self/fd/{fd}')) == w.SUP.parent
                    and w.SUP.read_bytes() != self.original[w.SUP]):
                triggered.append(w.SUP)
                # This exact candidate payload was never written by the updater.
                w.CHECK.write_bytes(b'new checker')
                raise OSError('injected post-rename directory fsync failure')
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_first_artifact_sync):
            with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
                self.apply()
        self.assertEqual(triggered, [w.SUP])
        expected = self.original | {w.CHECK: b'new checker'}
        self.assertEqual({p: p.read_bytes() for p in expected}, expected)
        self.assertNotIn('start', [call.args[0] for call in self.services.call_args_list])

    def test_manifest_is_owned_even_when_its_directory_fsync_fails(self):
        fsync = os.fsync
        triggered = []

        def fail_manifest_sync(fd):
            if (not triggered and Path(os.readlink(f'/proc/self/fd/{fd}')) == w.STATE
                    and m.MANIFEST.read_bytes() != self.enrolled):
                triggered.append(m.MANIFEST)
                raise OSError('injected post-rename manifest fsync failure')
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_manifest_sync):
            with self.assertRaisesRegex(RuntimeError, 'previous files restored and verified') as caught:
                self.apply()
        self.assertNotIsInstance(caught.exception, tx.Refused)
        self.assertEqual(triggered, [m.MANIFEST])
        self.assertEqual({p: p.read_bytes() for p in self.original}, self.original)

    def test_new_systemd_dropin_prevents_rollback_restore_and_restart(self):
        self.health.side_effect = [None, RuntimeError('injected startup failure')]

        def systemd(args, **kwargs):
            if self.services.call_count >= 3 and 'DropInPaths' in args:
                return self.fake_systemd(args, **kwargs).replace('DropInPaths=\n',
                    'DropInPaths=/run/systemd/system/urfd-ng.service.d/operator.conf\n')
            return self.fake_systemd(args, **kwargs)

        self.systemd.side_effect = systemd
        with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive'):
            self.apply()
        self.assertEqual(w.BIN.read_bytes(), b'new urfd')
        self.assertEqual(m.MANIFEST.read_bytes(), self.enrolled)
        self.assertEqual([call.args[0] for call in self.services.call_args_list], ['stop', 'start', 'stop'])

    def test_checker_failure_is_prewrite_refusal(self):
        self.check.side_effect = RuntimeError('checker rejected synthetic configuration')
        with self.assertRaises(tx.Refused):
            self.apply()
        self.check.assert_called_once()
        self.no_mutation()

    def test_checker_runs_holding_native_lock_and_manifest_is_rechecked(self):
        different = self.enrolled + b' '

        def check(*_):
            with self.assertRaises(BlockingIOError):
                with m.locked(create=False):
                    self.fail('checker ran without holding the native lock')
            # Simulate a local root edit that doesn't honor the flock.
            m.MANIFEST.write_bytes(different)

        self.check.side_effect = check
        with self.assertRaises(tx.Refused):
            self.apply()
        self.no_mutation(manifest=different)

    def test_failed_rollback_attempt_is_inconclusive_and_continues_restoring(self):
        self.health.side_effect = [None, RuntimeError('injected startup failure'), None]
        atomic = m.atomic

        def fail_one_restore(path, data, mode, **kwargs):
            if path == w.BIN and data == self.original[w.BIN]:
                raise OSError('injected restore write failure')
            return atomic(path, data, mode, **kwargs)

        with patch.object(m, 'atomic', side_effect=fail_one_restore):
            with self.assertRaisesRegex(RuntimeError, 'rollback is inconclusive') as caught:
                self.apply()
        self.assertNotIsInstance(caught.exception, tx.Refused)
        self.assertEqual(w.BIN.read_bytes(), b'new urfd')
        self.assertEqual(w.CHECK.read_bytes(), self.original[w.CHECK])
        self.assertEqual(m.MANIFEST.read_bytes(), self.enrolled)
        self.assertEqual([call.args[0] for call in self.services.call_args_list], ['stop', 'start', 'stop'])

    def test_candidate_may_not_expand_dashboard_targets(self):
        self.candidate.entries['source/dashboard/added.js'] = None
        with self.assertRaises(tx.Refused):
            self.apply()
        self.build.assert_not_called()
        self.no_mutation()


@unittest.skipIf(os.geteuid() == 0 or not shutil.which('bwrap'), 'run sandbox proof as an ordinary user')
class SandboxTests(unittest.TestCase):
    def test_real_build_and_checker_run_without_host_privileges_or_network(self):
        # Only adapt the dedicated host account lookup to this non-root test.
        sources = {
            'Makefile': b'''all: urfd inicheck
urfd: check.c
	/usr/bin/test "$$(/usr/bin/id -u)" -eq 65534
	/usr/bin/test ! -e /usr/local/etc/urfd-ng/urfd.ini
	/usr/bin/test ! -e /run/systemd/private
	! /usr/bin/unshare -U /usr/bin/true
	! /usr/bin/test -w /source.tar
	$(CC) check.c -o urfd
inicheck: urfd
	/usr/bin/cp urfd inicheck
''',
            'urfd.mk': b'',
            'check.c': b'''#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>
int main(int argc, char **argv) {
    char expected[64];
    struct stat executable;
    struct statvfs sandbox;
    if (getuid() != 65534 || argc != 3 || strcmp(argv[1], "-q")) return 1;
    /* Keep a real pathname for AppArmor's exec transition, without allowing
       the checker to write or replace its own executable. */
    if (stat("/inicheck", &executable) || executable.st_nlink != 1 ||
        statvfs("/inicheck", &sandbox) || !(sandbox.f_flag & ST_RDONLY)) return 3;
    if (statvfs(argv[2], &sandbox) || !(sandbox.f_flag & ST_RDONLY)) return 4;
    FILE *f = fopen(argv[2], "r");
    if (!f || !fgets(expected, sizeof(expected), f)) return 2;
    return strcmp(expected, "synthetic config\\n") != 0;
}
''',
        }
        with (patch.object(tx.sandbox, '_account', return_value=(os.getuid(), os.getgid())),
              patch.object(tx.sandbox, 'MAX_PROCESSES', 1024)):
            urfd, checker = tx.sandbox.build(sources)
            self.assertTrue(urfd.startswith(b'\x7fELF'))
            self.assertEqual(urfd, checker)
            tx.sandbox.check(checker, b'synthetic config\n')
            with self.assertRaises(RuntimeError):
                tx.sandbox.check(checker, b'wrong config\n')
            with patch.object(tx.sandbox, 'BWRAP', '/no-approved-sandbox'):
                with self.assertRaises(RuntimeError):
                    tx.sandbox.build(sources)
