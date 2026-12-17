"""Fresh installer orchestration without APT, systemd, or host writes."""
import base64
import io
import os
from contextlib import ExitStack, nullcontext
from importlib import import_module
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from functools import partial
from unittest.mock import Mock, patch

from test_wizard import ROOT, load_wizard


KEY = Path('/verified/publisher.pub')
FINGERPRINT = 'SHA256:' + 'A' * 43
REVISION = 'a' * 40
POLICY = (REVISION, KEY, FINGERPRINT)
RECEIPT = 'b' * 64
PIN = 'ssh-ed25519 ' + base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + b'k' * 32).decode()


class FreshApprovedUpdatesTests(unittest.TestCase):
    def exercise(self, *, opt_in=True, confirm=True, invalid=False, provision_error=False,
                 timer_enabled=False, consent=False, timer_error=False):
        wizard = load_wizard()
        with patch.object(sys, 'path', [str(ROOT / 'installer'), *sys.path]):
            updater = import_module('approved_updates')
            provisioning = import_module('upgrade_provision')
            maintenance = import_module('maintenance')
        steps = []

        def run(*args, **kwargs):
            if len(args) >= 3 and args[:2] == ('/usr/bin/systemctl', 'show'):
                unit = args[2]
                fields = dict(LoadState='not-found', ActiveState='inactive', UnitFileState='', Job='',
                              FragmentPath='', DropInPaths='')
                if 'provision' in steps:
                    state = ('enabled' if timer_enabled else 'disabled') if unit.endswith('.timer') else 'static'
                    fields.update(LoadState='loaded', UnitFileState=state, FragmentPath=str(wizard.UNITDIR / unit))
                return subprocess.CompletedProcess(args, 0, stdout=''.join(f'{k}={v}\n' for k, v in fields.items()))
            steps.append(args)
            if timer_error and args[:2] == ('/usr/bin/systemctl', 'is-active'):
                raise subprocess.CalledProcessError(1, args)

        def verify_key(*args, **kwargs):
            steps.append(('key', *args, kwargs['expected_fingerprint']))
            if invalid:
                raise updater.Blocked('Publisher fingerprint mismatch')
            return PIN

        def finish(revision, pin, provision, *, receipt, resume):
            provision()
            steps.append(('enrolled', revision, pin, receipt, resume))

        def record(*, transaction):
            self.assertEqual(transaction, opt_in)
            steps.append('manifest')
            return RECEIPT

        def provision(source):
            steps.append('provision')
            if provision_error:
                raise provisioning.Refused('simulated refusal')

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / 'units').mkdir()
            # Python 3.12 rejects more than 20 statically nested blocks, so the
            # patches are entered through one ExitStack instead of one with-statement.
            with ExitStack() as stack:
                for cm in (
                        patch.multiple(wizard, DATA=dest/'data', STATE=dest/'state', WEB=dest/'web/dashboard', BIN=dest/'bin', CHECK=dest/'check', SUP=dest/'sup', NGCONF=dest/'nginx', UNITDIR=dest/'units', fresh_updater=Mock(return_value=Mock(finish_fresh_enrollment=finish))),
                        patch('sys.stdin', io.StringIO('INSTALL ON FRESH VM\n' if confirm else 'no\n')),
                        patch('sys.stdout', io.StringIO()),
                        patch.object(wizard, 'assert_fresh'),
                        patch.object(wizard, 'ensure_prerequisites', side_effect=lambda *, approved_updates=False: steps.append(('packages', approved_updates))),
                        patch.object(wizard, 'generate', return_value={'urfd.ini': ''}),
                        patch.object(wizard.shutil, 'copytree'),
                        patch.object(wizard.shutil, 'copyfile'),
                        patch.object(wizard, 'write_new'),
                        patch.object(Path, 'chmod'),
                        patch.object(Path, 'read_bytes', return_value=b'fixture'),
                        patch.object(wizard, 'run', side_effect=run),
                        patch.object(wizard.json, 'loads', return_value={'healthy': True, 'timestamp': wizard.time.time()}),
                        patch.object(Path, 'read_text', return_value='fixture'),
                        patch.object(wizard, 'verify_dashboard'),
                        patch.object(updater, 'public_key', side_effect=verify_key),
                        patch.object(provisioning, 'preflight', side_effect=lambda _: steps.append('preflight')),
                        patch.object(provisioning, 'provision', side_effect=provision),
                        patch.object(maintenance, 'record', side_effect=record),
                ):
                    stack.enter_context(cm)
                args: dict = {'approved_update': POLICY} if opt_in else {}
                if consent:
                    args['enable_approved_update_timer'] = True
                if invalid or provision_error or timer_enabled or timer_error:
                    message = 'fingerprint mismatch' if invalid else 'Reflector was installed'
                    with self.assertRaisesRegex(RuntimeError, message):
                        wizard.install({'protocols': ()}, **args)
                else:
                    wizard.install({'protocols': ()}, **args)
                if provision_error:
                    self.assertTrue(wizard.WEB.is_dir())
        return steps

    def test_explicit_verified_opt_in_provisions_after_manifest_and_enrolls_manual(self):
        steps = self.exercise()
        self.assertLess(steps.index(('key', KEY, FINGERPRINT)), steps.index(('packages', True)))
        self.assertLess(steps.index(('packages', True)), steps.index('preflight'))
        self.assertLess(steps.index('preflight'), steps.index('manifest'))
        self.assertLess(steps.index('manifest'), steps.index('provision'))
        self.assertEqual(steps[-2], ('/usr/bin/systemctl', 'daemon-reload'))
        self.assertEqual(steps[-1], ('enrolled', REVISION, PIN, RECEIPT, False))
        self.assertFalse(any(isinstance(s, tuple) and len(s) >= 3 and Path(s[0]).name == 'systemctl'
                             and s[1] in ('enable', 'start') and any('approved-update' in arg for arg in s)
                             for s in steps))

    def test_default_install_leaves_updater_untouched(self):
        steps = self.exercise(opt_in=False)
        self.assertIn(('packages', False), steps)
        self.assertEqual(steps[-1], 'manifest')
        self.assertNotIn('preflight', steps)
        self.assertFalse(any(isinstance(s, tuple) and s[0] == 'key' for s in steps))

    def test_cancelled_opt_in_does_not_validate_or_provision(self):
        self.assertEqual(self.exercise(confirm=False), [])

    def test_invalid_publisher_refuses_before_any_install_work(self):
        self.assertEqual(self.exercise(invalid=True), [('key', KEY, FINGERPRINT)])

    def test_provision_refusal_leaves_healthy_base_install_and_does_not_enroll(self):
        steps = self.exercise(provision_error=True)
        self.assertEqual(steps[-2:], ['manifest', 'provision'])

    def test_unexpected_enabled_timer_prevents_enrollment(self):
        steps = self.exercise(timer_enabled=True, consent=True)
        self.assertEqual(steps[-1], ('/usr/bin/systemctl', 'daemon-reload'))

    def test_timer_consent_starts_only_timer_after_manual_enrollment(self):
        steps = self.exercise(consent=True)
        timer = 'urf-approved-update.timer'
        self.assertEqual(steps[-4:], [
            ('enrolled', REVISION, PIN, RECEIPT, False),
            ('/usr/bin/systemctl', 'enable', '--now', timer),
            ('/usr/bin/systemctl', 'is-enabled', '--quiet', timer),
            ('/usr/bin/systemctl', 'is-active', '--quiet', timer)])

    def test_timer_verification_failure_disables_and_stops_only_timer(self):
        steps = self.exercise(consent=True, timer_error=True)
        self.assertEqual(steps[-1], ('/usr/bin/systemctl', 'disable', '--now', 'urf-approved-update.timer'))

    def test_timer_flag_requires_fresh_install_with_all_policy_fields(self):
        wizard = load_wizard()
        flag = '--enable-approved-update-timer'
        complete = ['--approved-update-installed', REVISION, '--approved-update-signing-key', str(KEY),
                    '--approved-update-fingerprint', FINGERPRINT]
        with patch.object(wizard, 'collect') as collect, patch('sys.stderr', io.StringIO()) as stderr:
            for argv in ([flag], ['--install', flag], ['--resume-approved-update', flag, *complete]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit) as stopped:
                    wizard.main(argv)
                self.assertEqual(stopped.exception.code, 2)
            self.assertIn('requires --install', stderr.getvalue())
        collect.assert_not_called()

    def test_timer_flag_reaches_snapshot_and_install(self):
        wizard = load_wizard()
        args = ['--install', '--enable-approved-update-timer', '--approved-update-installed', REVISION,
                '--approved-update-signing-key', str(KEY), '--approved-update-fingerprint', FINGERPRINT]
        options = {'callsign': 'URF123', 'modules': 'A', 'protocols': ()}
        with patch.object(os, 'geteuid', return_value=0), patch('sys.stdin', io.StringIO()), \
                patch('sys.stdout', io.StringIO()), patch.object(os, 'umask'), \
                patch.object(wizard, 'run_approved_snapshot') as launch, patch.object(wizard, 'assert_fresh'), \
                patch.object(wizard, 'collect', return_value=options), patch.object(wizard, 'install') as install:
            launch.return_value = 0
            wizard.main(args)
            launch.assert_called_once_with(args, REVISION, KEY)
            wizard.main(args, snapshot=True)
            install.assert_called_once_with(options, None, admin_password_socket=None, approved_update=POLICY,
                                            enable_approved_update_timer=True)

    def test_cli_requires_all_policy_fields_and_install_mode(self):
        wizard = load_wizard()
        complete = ['--approved-update-installed', REVISION, '--approved-update-signing-key', str(KEY),
                    '--approved-update-fingerprint', FINGERPRINT]
        with patch.object(wizard, 'collect') as collect, patch('sys.stderr', io.StringIO()):
            for argv in (complete, ['--install', *complete[:-2]]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit) as stopped:
                    wizard.main(argv)
                self.assertEqual(stopped.exception.code, 2)
        collect.assert_not_called()

    def test_snapshot_ignores_worktree_index_and_later_mutation(self):
        wizard = load_wizard()
        with patch.object(sys, 'path', [str(ROOT / 'installer'), *sys.path]):
            source_module = import_module('fresh_update_source')
            snapshot = source_module.snapshot
            updater = import_module('approved_updates')
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / 'repo'
            repo.mkdir()

            def git(*args, data=None):
                return subprocess.run(['/usr/bin/git', *args], cwd=repo, input=data,
                                      capture_output=True, check=True).stdout.strip()

            git('init', '--object-format=sha1', '-q')
            original = b'committed installer\n'
            (repo / 'setup.sh').write_bytes(original)
            (repo / 'setup.sh').chmod(0o755)
            (repo / 'installer').mkdir()
            (repo / 'installer/helper.py').write_text('VALUE = "committed"\n')
            bundled_key = repo / 'installer/update-publisher.pub'
            bundled_key.write_text('committed public key\n')
            (repo / 'installer/wizard.py').write_text(
                'import sys\nfrom pathlib import Path\nfrom helper import VALUE\n'
                'def entrypoint(*, snapshot):\n'
                '    assert snapshot and VALUE == "committed"\n'
                '    assert Path("setup.sh").read_bytes() == b"committed installer\\n"\n'
                '    assert not Path("ignored.py").exists()\n'
                '    assert sys.argv[1:3] == ["--install", "--enable-approved-update-timer"]\n'
                '    key = Path(sys.argv[-1])\n'
                '    assert key.is_absolute()\n'
                '    if key.name == "update-publisher.pub":\n'
                '        assert key == Path.cwd() / "installer" / "update-publisher.pub"\n'
                '        assert key.read_bytes() == b"committed public key\\n"\n'
                '    else:\n'
                '        assert key.name == "publisher.pub"\n')
            (repo / '.gitignore').write_text('ignored.py\n')
            git('add', '--', 'setup.sh', '.gitignore', 'installer')
            tree = git('write-tree')
            identity = b'Fixture <fixture@example.invalid> 1700000000 +0000'
            revision = git('hash-object', '-t', 'commit', '-w', '--stdin',
                           data=b'tree ' + tree + b'\nauthor ' + identity + b'\ncommitter ' + identity + b'\n\nfixture\n').decode()
            git('update-ref', 'HEAD', revision)
            (repo / 'ignored.py').write_text('ignored')
            (repo / 'setup.sh').write_text('index')
            git('add', '--', 'setup.sh')
            with snapshot(repo, revision, parent=base) as source:
                (repo / 'setup.sh').write_text('live mutation')
                self.assertEqual((source / 'setup.sh').read_bytes(), original)
                self.assertEqual(source.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual((source / 'setup.sh').stat().st_mode & 0o777, 0o700)
                self.assertFalse((source / 'ignored.py').exists())
            self.assertFalse(source.exists())
            with self.assertRaisesRegex(updater.Blocked, 'exact specified commit'), snapshot(repo, REVISION, parent=base):
                self.fail('wrong revision accepted')
            (repo / 'installer/helper.py').write_text('raise RuntimeError("live helper loaded")\n')
            bundled_key.write_text('replacement public key\n')
            with patch.object(wizard, 'ROOT', repo), patch.object(wizard, 'UPDATE_PUBLISHER_KEY', bundled_key), \
                    patch.object(os, 'geteuid', return_value=0), \
                    patch.object(updater, 'trusted_parents'), \
                    patch.object(source_module, 'snapshot', partial(snapshot, parent=base)):
                for key in (Path('publisher.pub'), bundled_key):
                    with self.subTest(key=key):
                        self.assertEqual(wizard.run_approved_snapshot(['--install', '--enable-approved-update-timer'],
                                                                       revision, key), 0)

    def test_partial_and_post_replace_failure_are_read_only_inspectable_and_resumable(self):
        with patch.object(sys, 'path', [str(ROOT / 'installer'), *sys.path]):
            updater = import_module('approved_updates')
        for after_replace in (False, True):
            with self.subTest(after_replace=after_replace), tempfile.TemporaryDirectory() as tmp:
                state = updater.State(Path(tmp) / 'update', owner=os.geteuid(), verify_ancestors=False)
                native = Mock()
                current = RECEIPT

                def verify(expected):
                    if expected != current:
                        raise updater.Blocked('Native software receipt differs')

                checker = Mock(side_effect=verify)
                native.fresh_enrollment_lock.side_effect = lambda: nullcontext(checker)
                worker = updater.Worker(state, None, native)
                state.open(create=True)
                self.assertEqual(worker.enrollment_status()['policy'], 'absent')
                self.assertEqual(list(state.path.iterdir()), [])
                provision = Mock()
                original_write = state.write

                def write_then_fail(name, value):
                    original_write(name, value)
                    if name == 'policy.json':
                        raise OSError('late policy write error')

                if not after_replace:
                    provision.side_effect = OSError('partial provisioning')
                with patch.object(state, 'write', side_effect=write_then_fail), self.assertRaises(OSError):
                    worker.finish_fresh_enrollment(REVISION, PIN, provision, receipt=RECEIPT)
                checker.reset_mock()
                before = {p.name: p.read_bytes() for p in state.path.iterdir()}
                result = worker.enrollment_status()
                self.assertEqual(result['policy'], 'present' if after_replace else 'absent')
                self.assertTrue(result['fresh_recovery_record'])
                with self.assertRaisesRegex(updater.Blocked, 'Incomplete fresh updater enrollment'):
                    worker.require_no_bootstrap()
                self.assertEqual({p.name: p.read_bytes() for p in state.path.iterdir()}, before)
                checker.assert_not_called()
                provision.reset_mock(side_effect=True)
                with self.assertRaises(updater.Blocked):
                    worker.finish_fresh_enrollment('c' * 40, PIN, provision, resume=True)
                current = 'd' * 64
                with self.assertRaisesRegex(updater.Blocked, 'receipt differs'):
                    worker.finish_fresh_enrollment(REVISION, PIN, provision, resume=True)
                provision.assert_not_called()
                current = RECEIPT
                worker.finish_fresh_enrollment(REVISION, PIN, provision, resume=True)
                provision.assert_called_once_with()
                self.assertEqual(worker.policy()['mode'], 'manual')
                self.assertFalse(worker.enrollment_status()['fresh_recovery_record'])
