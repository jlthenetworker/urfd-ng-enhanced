import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE = 'a' * 40
APPROVAL = 'b' * 40
PIN = 'SHA256:' + 'A' * 43


def launcher():
    path = ROOT / 'upgrade-existing.py'
    if not path.is_file():
        raise AssertionError('The one-command upgrade entry point has not been implemented')
    spec = importlib.util.spec_from_file_location('upgrade_existing', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Host:
    def __init__(self):
        self.calls = []
        self.response = {'candidate': CANDIDATE, 'approval': APPROVAL}
        self.result = {'format': 1, 'mode': 'manual', 'phase': 'updated',
                       'installed': CANDIDATE, **self.response}

    def preflight(self):
        self.calls.append('preflight')
        return 'migration plan'

    def provision(self):
        self.calls.append('provision')

    def offer(self):
        self.calls.append('offer')
        return self.response

    def migrate(self, plan):
        if plan != 'migration plan':
            raise AssertionError('Missing the verified preflight plan')
        self.calls.append('migrate')

    def bootstrap(self, candidate, approval):
        if (candidate, approval) != (CANDIDATE, APPROVAL):
            raise AssertionError('Bootstrap must match the confirmed release')
        self.calls.append('bootstrap')
        return self.result

    def enable_manual_timer(self):
        self.calls.append('timer')

    def verify_web(self):
        self.calls.append('web')


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.cli = launcher()
        self.host = Host()
        self.release = SimpleNamespace(candidate=CANDIDATE, approval=APPROVAL, fingerprint=PIN)
        self.output = []

    def run_upgrade(self, answer='UPDATE'):
        def confirm(prompt):
            self.output.append(prompt)
            self.host.calls.append('confirm')
            return answer
        return self.cli.upgrade(self.host, self.release, confirm, self.output.append)

    def test_single_confirmation_and_manual_timer_only_after_exact_install(self):
        self.assertTrue(self.run_upgrade())
        self.assertEqual(self.host.calls, ['preflight', 'web', 'confirm', 'provision', 'offer', 'migrate', 'bootstrap', 'web', 'timer'])
        text = '\n'.join(self.output).lower()
        for expected in ('disconnect', CANDIDATE, APPROVAL, 'admin', 'manual'):
            self.assertIn(expected, text)

    def test_cancel_does_not_write_or_restart(self):
        self.assertFalse(self.run_upgrade('no'))
        self.assertEqual(self.host.calls, ['preflight', 'web', 'confirm'])

    def test_other_signer_offer_or_changed_tag_never_migrates_or_installs(self):
        self.host.response['approval'] = 'c' * 40
        with self.assertRaisesRegex(self.cli.UpgradeError, 'release approval'):
            self.run_upgrade()
        self.assertEqual(self.host.calls, ['preflight', 'web', 'confirm', 'provision', 'offer'])

    def test_inconsistent_receipt_does_not_enable_timer(self):
        self.host.result['mode'] = 'automatic'
        with self.assertRaisesRegex(self.cli.UpgradeError, 'installation result'):
            self.run_upgrade()
        self.assertNotIn('timer', self.host.calls)

    def test_native_failure_does_not_enable_timer_or_retry_bootstrap(self):
        def fail(**_kwargs):
            self.host.calls.append('bootstrap')
            raise self.cli.UpgradeError('native install stopped')
        with patch.object(self.host, 'bootstrap', side_effect=fail), self.assertRaisesRegex(
                self.cli.UpgradeError, 'native install stopped'):
            self.run_upgrade()
        self.assertEqual(self.host.calls.count('bootstrap'), 1)
        self.assertNotIn('timer', self.host.calls)

    def test_already_monitor_only_supervisor_is_not_migrated(self):
        def monitor_only():
            self.host.calls.append('preflight')
        with patch.object(self.host, 'preflight', side_effect=monitor_only):
            self.assertTrue(self.run_upgrade())
        self.assertEqual(self.host.calls, ['preflight', 'web', 'confirm', 'provision', 'offer', 'bootstrap', 'web', 'timer'])

    def test_bad_post_update_routing_does_not_enable_the_timer(self):
        with patch.object(self.host, 'verify_web', side_effect=[None, self.cli.UpgradeError('route not verified')]):
            with self.assertRaisesRegex(self.cli.UpgradeError, 'installed.*route not verified'):
                self.run_upgrade()
        self.assertNotIn('timer', self.host.calls)

    def test_timer_failure_does_not_claim_upgrade_failed_or_replay_install(self):
        def fail():
            self.host.calls.append('timer')
            raise self.cli.UpgradeError('simulated timer start failure')
        self.host.enable_manual_timer = fail
        with self.assertRaisesRegex(self.cli.UpgradeError, r'(?i)installed.*do not rerun'):
            self.run_upgrade()
        self.assertEqual(self.host.calls.count('bootstrap'), 1)

    def test_existing_active_timer_refuses_read_only_preflight(self):
        host = object.__new__(self.cli.NativeHost)
        show = SimpleNamespace(returncode=0, stdout=b'LoadState=loaded\nActiveState=active\nUnitFileState=enabled\nJob=\n')
        with patch.object(self.cli.subprocess, 'run', return_value=show) as run:
            with self.assertRaisesRegex(self.cli.UpgradeError, 'existing update timer or service'):
                host.assert_updater_idle()
        self.assertEqual([call.args[0][2] for call in run.call_args_list], ['show'])

    def test_timer_with_a_loaded_drop_in_is_never_enabled(self):
        host = object.__new__(self.cli.NativeHost)
        original = {'FragmentPath': '/etc/systemd/system/' + self.cli.TIMER, 'DropInPaths': '/etc/systemd/system/custom.conf'}
        with patch.object(host, 'assert_updater_idle'), patch.object(host, 'unit_fields', return_value=original), \
                self.assertRaisesRegex(self.cli.UpgradeError, 'timer unit'):
            host.assert_updater_contract()

    def test_real_noble_unit_contract_allows_reclaimed_inactive_timer(self):
        host = object.__new__(self.cli.NativeHost)
        # Captured from a fresh Ubuntu 24.04 systemd 255.4 manager with the
        # unchanged, disabled timer and static service; neither unit started.
        common: dict[str, str] = dict.fromkeys(('DropInPaths', 'SourcePath', 'OnFailure', 'OnSuccess', 'OnFailureOf', 'OnSuccessOf',
                                'PartOf', 'ConsistsOf', 'BindsTo', 'BoundBy', 'Requisite', 'RequisiteOf',
                                'RequiredBy', 'Upholds', 'UpheldBy', 'PropagatesStopTo', 'StopPropagatedFrom',
                                'JoinsNamespaceOf', 'WantedBy', 'ConflictedBy', 'TriggeredBy'), '')
        common.update(LoadState='loaded', NeedDaemonReload='no', Transient='no', DefaultDependencies='yes',
                      FailureAction='none', SuccessAction='none', StartLimitAction='none', JobTimeoutAction='none',
                      Conflicts='shutdown.target')
        timer = dict(common, FragmentPath='/etc/systemd/system/' + self.cli.TIMER, Triggers=self.cli.SERVICE,
                     Wants='', Requires='sysinit.target', After='sysinit.target',
                     Before='timers.target ' + self.cli.SERVICE + ' shutdown.target')
        service = dict(common, FragmentPath='/etc/systemd/system/' + self.cli.SERVICE, Triggers='',
                       Type='oneshot', RemainAfterExit='no', User='root', Group='root', KillMode='control-group',
                       Requires='system.slice sysinit.target', Wants='network-online.target', Before='shutdown.target',
                       After='system.slice sysinit.target network-online.target systemd-journald.socket basic.target')
        typed_commands = SimpleNamespace(_unit_commands=lambda *_: None)
        def fields(unit, keys):
            return {key: value for key, value in (timer if unit == self.cli.TIMER else service).items() if key in keys}

        with patch.object(host, 'assert_updater_idle'), patch.object(host, 'unit_fields', side_effect=fields), \
                patch.object(self.cli.importlib, 'import_module', return_value=typed_commands):
            host.assert_updater_contract()
            service['TriggeredBy'] = self.cli.TIMER
            host.assert_updater_contract()
            service['TriggeredBy'] = 'unrelated.timer'
            with self.assertRaisesRegex(self.cli.UpgradeError, 'timer unit'):
                host.assert_updater_contract()
            service['TriggeredBy'] = ''
            timer['Triggers'] = ''
            with self.assertRaisesRegex(self.cli.UpgradeError, 'timer unit'):
                host.assert_updater_contract()

    def test_bootstrap_uses_native_timeouts_not_an_outer_kill_deadline(self):
        host = object.__new__(self.cli.NativeHost)
        host.publisher = Path('/not-used')
        host.release = self.release
        result = SimpleNamespace(returncode=0, stdout=b'{}')
        with patch.object(self.cli.subprocess, 'run', return_value=result) as run, \
                patch.object(host, 'assert_updater_contract'):
            host.bootstrap(CANDIDATE, APPROVAL)
        self.assertIsNone(run.call_args.kwargs.get('timeout'))

    def test_failed_timer_start_is_never_persistently_enabled(self):
        host = object.__new__(self.cli.NativeHost)
        with patch.object(host, 'systemctl', side_effect=[OSError('failed start'), None]) as ctl:
            with self.assertRaises((OSError, self.cli.UpgradeError)):
                host._activate_timer()
        self.assertEqual([call.args[0] for call in ctl.call_args_list], ['start', 'stop'])

    def test_failed_enable_verification_retires_own_timer_enablement(self):
        host = object.__new__(self.cli.NativeHost)
        with patch.object(host, 'systemctl', side_effect=[None, None, None, OSError('enable not verified'), None, None]) as ctl:
            with self.assertRaises((OSError, self.cli.UpgradeError)):
                host._activate_timer()
        self.assertEqual([call.args[0] for call in ctl.call_args_list],
                         ['start', 'is-active', 'enable', 'is-enabled', 'stop', 'disable'])

    def test_timer_rechecks_manual_policy_and_receipt_under_the_worker_lock(self):
        from test_approved_updates import signed_repo
        import approved_updates as api

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, key, _, _, _, _ = signed_repo(root)
            pin = api.public_key(key)
            receipt = '1' * 64
            host = object.__new__(self.cli.NativeHost)
            host.release, host.publisher, host.root = self.release, key, root
            host.provisioning = SimpleNamespace(preflight=lambda _: None)
            state = api.State(root / 'channel', owner=os.geteuid(), verify_ancestors=False)
            state.open(create=True)
            host.worker = SimpleNamespace(Worker=api.Worker, State=lambda: state, LIGHTTPD=api.LIGHTTPD,
                                          public_key=lambda *_args, **_kwargs: pin)
            record = {'format': 1, 'installed': CANDIDATE, 'mode': 'automatic', 'signing_key': pin,
                      'receipt': receipt, 'layout': api.LIGHTTPD}
            state.write('policy.json', record)
            state.write('status.json', {**self.host.result, 'checked_at': 1})
            state.write('approval-floor.json', {'format': 1, 'number': '1', 'approval': APPROVAL})
            native = SimpleNamespace(receipt_for_revision=lambda _: receipt)

            def assert_locked():
                with self.assertRaises(api.Busy):
                    with state.lock('worker.lock', nonblocking=True):
                        self.fail('The state must stay locked while the timer starts')

            with patch.object(host, 'assert_updater_contract'), \
                    patch.object(self.cli.importlib, 'import_module', return_value=native), \
                    patch.object(host, '_activate_timer', side_effect=assert_locked) as start:
                with self.assertRaisesRegex(self.cli.UpgradeError, 'manual-mode enrollment'):
                    host.enable_manual_timer()
                start.assert_not_called()
                state.write('policy.json', {**record, 'mode': 'manual'})
                host.enable_manual_timer()
                start.assert_called_once()

    def test_release_descriptor_rejects_extra_fields_and_noncanonical_ids(self):
        info = {'format': 1, 'candidate': CANDIDATE, 'approval': APPROVAL, 'fingerprint': PIN}
        self.assertEqual(self.cli.parse_release(json.dumps(info).encode()).approval, APPROVAL)
        for bad in ({**info, 'other': 'unexpected'}, {**info, 'format': True},
                    {**info, 'candidate': CANDIDATE.upper()}, {**info, 'approval': 'short'},
                    {**info, 'fingerprint': 'not a fingerprint'}):
            with self.subTest(bad=bad), self.assertRaises(self.cli.UpgradeError):
                self.cli.parse_release(json.dumps(bad).encode())
        with self.assertRaises(self.cli.UpgradeError):
            self.cli.parse_release(b'{"format":1,' + json.dumps(info).encode()[1:])

    def test_trusted_release_does_not_follow_symlinked_payload(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / 'file').write_bytes(b'valid')
            (root / 'alias').symlink_to(root / 'file')
            with self.assertRaises(OSError):
                self.cli.read_release_file(root / 'alias', 1024, owner=root.stat().st_uid)


if __name__ == '__main__':
    unittest.main()
