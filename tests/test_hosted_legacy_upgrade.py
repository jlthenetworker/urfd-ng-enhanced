"""Local checks for the hosted harness's refusal and isolation boundaries."""
from contextlib import contextmanager
import fcntl
from importlib import import_module
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import approved_update_hosted_lighttpd as lighttpd


class Channel:
    def __init__(self, path):
        self.path = path
        self.policy = path / 'policy.json'
        self.held = path / '.hosted-timer-policy-held'
        self.policy.write_bytes(b'{"mode":"manual"}\n')
        self.calls = []

    def open(self):
        return True

    @contextmanager
    def lock(self, name, *, nonblocking):
        self.calls.append(('lock', name, nonblocking))
        try:
            yield
        finally:
            self.calls.append(('unlock',))

    def read(self, name):
        assert name == 'policy.json' and self.policy.is_file()
        return {'mode': 'manual'}, self.policy.stat().st_mtime_ns


class HostedLegacyUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)

    def test_upgrade_acceptance_refuses_locally_before_provisioning(self):
        env = {key: val for key, val in os.environ.items()
               if key not in (*lighttpd.h.HOSTED_ENV, lighttpd.OPT_IN)}
        result = subprocess.run([sys.executable, '-I', '-B', str(lighttpd.__file__), 'accept-upgrade'],
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Explicitly opted-in GitHub-hosted Ubuntu 24.04 workflow_dispatch only', result.stderr)

    def test_upgrade_refusal_identifies_stage_without_exposing_exception_details(self):
        for message, expected in (
                ('Unsupported legacy supervisor interpreter environment', 'supervisor interpreter'),
                ('The reflector WebSocket upgrade did not succeed through Lighttpd at /ws.', 'websocket'),
                ('Unsupported loaded systemd lifecycle for Lighttpd reflector', 'loaded service contract'),
                ('Private fixture payload must not appear', 'unclassified refusal')):
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(lighttpd.UpgradeStageFailed, '^bundle preflight / ' + expected + '$') as err:
                    with lighttpd.upgrade_stage('bundle preflight', ValueError):
                        raise ValueError(message)
                self.assertNotIn(message, str(err.exception))

    def test_timer_category_survives_the_launcher_error_handler(self):
        entry = runpy.run_path(str(lighttpd.h.ROOT / 'upgrade-existing.py'))
        error = entry['UpgradeError']
        release = SimpleNamespace(candidate='a' * 40, approval='b' * 40, fingerprint='test')
        offer = {'candidate': release.candidate, 'approval': release.approval}

        def timer():
            with lighttpd.upgrade_stage('manual timer activation', error):
                raise error('The exact manual-mode enrollment or installed receipt changed.')

        host = SimpleNamespace(preflight=lambda: None, verify_web=lambda: None, provision=lambda: None,
                               offer=lambda: offer, enable_manual_timer=timer,
                               bootstrap=lambda **expected: {**expected, 'format': 1, 'mode': 'manual',
                                                              'phase': 'updated', 'installed': release.candidate})
        with self.assertRaisesRegex(lighttpd.UpgradeStageFailed, '^manual timer activation / manual enrollment$'):
            with lighttpd.upgrade_stage('confirmed upgrade orchestration', error):
                entry['upgrade'](host, release, lambda _: 'UPDATE', lambda _: None)

    def test_migration_reports_original_refusal_even_if_rollback_also_fails(self):
        with self.assertRaisesRegex(lighttpd.UpgradeStageFailed,
                                    '^supervisor migration / stop verification / recovery not verified$') as err:
            with lighttpd.upgrade_stage('supervisor migration', ValueError):
                try:
                    try:
                        try:
                            raise RuntimeError('Cannot establish supervisor is stopped')
                        except RuntimeError:
                            raise RuntimeError('Concurrent supervisor invocation during rollback') from None
                    except RuntimeError:
                        raise RuntimeError('Supervisor migration not verified; inspect private recovery evidence at /private/fixture') from None
                except RuntimeError as exc:
                    raise ValueError(str(exc)) from None
        self.assertNotIn('/private/fixture', str(err.exception))

    def test_migration_hides_unknown_exception_data_even_after_verified_restore(self):
        with self.assertRaisesRegex(lighttpd.UpgradeStageFailed,
                                    '^supervisor migration / unknown cause / prior state restored$') as err:
            with lighttpd.upgrade_stage('supervisor migration', ValueError):
                try:
                    raise OSError('confidential fixture payload')
                except OSError:
                    raise ValueError('Supervisor migration failed; prior state restored; private backup at /private/fixture') from None
        self.assertNotIn('confidential fixture payload', str(err.exception))
        self.assertNotIn('/private/fixture', str(err.exception))

    def test_migration_reports_busy_transaction_lock_through_suppressed_context(self):
        with patch.object(sys, 'path', [str(lighttpd.h.ROOT / 'installer'), *sys.path]):
            migration = import_module('legacy_supervisor_upgrade')
        entry = runpy.run_path(str(lighttpd.h.ROOT / 'upgrade-existing.py'))
        host = SimpleNamespace(supervisor=migration)
        plan = migration.Plan(None, (), (), (), None, None, b'')
        lock = self.scratch / 'transaction.lock'
        with lock.open('x+b') as held:
            lock.chmod(0o600)
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(held.fileno())
            # Substitute root ownership for the scratch fixture, not the flock.
            root_owned = os.stat_result((*info[:4], 0, *info[5:]))
            with (patch.object(migration.lighttpd, '_root'), patch.object(migration, '_snapshot', return_value=plan),
                  patch.object(migration.w, 'STATE', self.scratch), patch.object(migration.w, 'DATA', self.scratch),
                  patch.object(migration.m, 'safe_parents'), patch.object(migration.os, 'fstat', return_value=root_owned),
                  patch.object(migration, '_backup', side_effect=AssertionError('contended migration reached backup'))):
                with self.assertRaises(lighttpd.UpgradeStageFailed) as err:
                    with lighttpd.upgrade_stage('supervisor migration', entry['UpgradeError']):
                        entry['NativeHost'].migrate(host, plan)
        launcher = err.exception.__context__
        assert launcher is not None
        self.assertIsInstance(launcher, entry['UpgradeError'])
        self.assertTrue(launcher.__suppress_context__)
        refusal = launcher.__context__
        assert refusal is not None
        self.assertIsInstance(refusal, migration.Refused)
        self.assertTrue(refusal.__suppress_context__)
        self.assertIsInstance(refusal.__context__, BlockingIOError)
        self.assertTrue(err.exception.__suppress_context__)
        self.assertEqual(str(err.exception), 'supervisor migration / transaction lock busy')

    def test_archive_worker_refuses_nonfixture_source_and_polling_commands(self):
        with patch.object(lighttpd.h, 'command') as command:
            for url, action in [('https://example.test/fixture.git', 'offer-lighttpd'),
                                ('https://127.0.0.1:1234/fixture.git', 'run')]:
                with self.subTest(url=url, action=action), self.assertRaises(lighttpd.h.CheckFailed):
                    lighttpd.fixture_worker(url, 'a' * 40, action)
            command.assert_not_called()

    def test_archive_worker_passes_only_fixture_source_anchor_and_original_cli_arguments(self):
        worker = self.scratch / 'approved_updates.py'
        worker.write_text('''
import json, sys
BOOTSTRAP_ANCHOR = None
class GitSource:
    def __init__(self, url):
        self.url = url
def main(argv):
    assert sys.flags.isolated and sys.dont_write_bytecode
    print(json.dumps([GitSource().url, BOOTSTRAP_ANCHOR, *argv]))
    return 0
''')
        url = 'https://127.0.0.1:1234/fixture.git'
        anchor = 'a' * 40
        args = ('bootstrap-lighttpd', '--candidate', 'b' * 40, '--approval', 'c' * 40)
        with patch.object(lighttpd.h, 'TRUSTED', self.scratch):
            self.assertEqual(lighttpd.fixture_worker(url, anchor, *args), [url, anchor, *args])

    def test_timer_cleanup_stops_service_before_releasing_worker_lock(self):
        state = Channel(self.scratch)
        original = state.policy.stat().st_ino

        def systemctl(*args, check=True):
            self.assertFalse(state.policy.exists())
            state.calls.append(args)
            if args[0] == 'is-enabled':
                self.assertFalse(check)
                return subprocess.CompletedProcess(args, 1, stdout=b'disabled\n')
            return subprocess.CompletedProcess(args, 0, stdout=b'inactive\n')

        with patch.object(lighttpd, 'systemctl', side_effect=systemctl):
            with self.assertRaisesRegex(RuntimeError, 'synthetic failure'):
                with state.lock('worker.lock', nonblocking=True), lighttpd.prevent_timer_transfer(state):
                    self.assertFalse(state.policy.exists())
                    self.assertTrue(state.held.exists())
                    state.calls.append(('enable + start',))
                    raise RuntimeError('synthetic failure')
        self.assertEqual(state.calls, [
            ('lock', 'worker.lock', True), ('enable + start',), ('stop', lighttpd.TIMER),
            ('stop', lighttpd.UPDATE_SERVICE),
            ('show', '--property=ActiveState', '--value', lighttpd.TIMER),
            ('show', '--property=ActiveState', '--value', lighttpd.UPDATE_SERVICE),
            ('disable', '--no-reload', lighttpd.TIMER),
            ('is-enabled', lighttpd.TIMER), ('unlock',)])
        self.assertFalse(state.held.exists())
        self.assertEqual(state.policy.stat().st_ino, original)

    def test_timer_disarm_failure_leaves_policy_absent(self):
        state = Channel(self.scratch)
        with patch.object(lighttpd, 'systemctl', side_effect=lighttpd.h.CheckFailed('synthetic stop failure')):
            with self.assertRaisesRegex(lighttpd.h.CheckFailed, 'synthetic stop failure'):
                with lighttpd.prevent_timer_transfer(state):
                    self.assertFalse(state.policy.exists())
        self.assertFalse(state.policy.exists())
        self.assertEqual(state.held.read_bytes(), b'{"mode":"manual"}\n')
