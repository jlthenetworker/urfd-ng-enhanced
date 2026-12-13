"""The disposable-runner setup must keep the native sandbox fail-closed."""
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import approved_update_hosted as hosted
import approved_update_hosted_lighttpd as lighttpd
import approved_update_hosted_runner as runner


class SandboxPrerequisiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.policy = Path(self.tmp.name) / 'restriction'
        self.policy.write_text('1\n')
        self.probes = []
        self.loads = []
        self.fail_first = True
        self.fail_second = False

    def probe(self, uid, gid):
        self.probes.append((uid, gid))
        success = not (self.fail_first if len(self.probes) == 1 else self.fail_second)
        return subprocess.CompletedProcess([], 0 if success else 1, stderr=b'bwrap: denied\n')

    def test_uses_packaged_profile_only_if_restriction_blocks_probe(self):
        with patch.object(runner, 'USERNS_RESTRICTION', self.policy), \
                patch.object(runner, 'probe', side_effect=self.probe), \
                patch.object(runner, 'load_packaged_profile', side_effect=lambda: self.loads.append(True)):
            runner.prepare(1000, 1001)
        self.assertEqual(self.probes, [(1000, 1001)] * 2)
        self.assertEqual(self.loads, [True])
        self.assertEqual(self.policy.read_text(), '1\n')

    def test_working_sandbox_does_not_load_policy(self):
        self.fail_first = False
        with patch.object(runner, 'probe', side_effect=self.probe), \
                patch.object(runner, 'load_packaged_profile') as load:
            runner.prepare(1000, 1001)
        load.assert_not_called()
        self.assertEqual(self.probes, [(1000, 1001)])

    def test_unrelated_failure_does_not_load_policy(self):
        self.policy.write_text('0\n')
        with patch.object(runner, 'USERNS_RESTRICTION', self.policy), \
                patch.object(runner, 'probe', side_effect=self.probe), \
                patch.object(runner, 'load_packaged_profile') as load:
            with self.assertRaisesRegex(hosted.CheckFailed, 'sandbox prerequisite failed'):
                runner.prepare(1000, 1001)
        load.assert_not_called()

    def test_probe_must_succeed_after_loading_policy(self):
        self.fail_second = True
        with patch.object(runner, 'USERNS_RESTRICTION', self.policy), \
                patch.object(runner, 'probe', side_effect=self.probe), \
                patch.object(runner, 'load_packaged_profile'):
            with self.assertRaisesRegex(hosted.CheckFailed, 'after loading'):
                runner.prepare(1000, 1001)
        self.assertEqual(self.probes, [(1000, 1001)] * 2)

    def test_local_entry_refuses_before_setup(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(runner, 'prepare') as prepare:
            with self.assertRaisesRegex(hosted.CheckFailed, 'Explicitly opted-in'):
                runner.main()
        prepare.assert_not_called()


class FreshLighttpdFixtureTests(unittest.TestCase):
    def test_package_configuration_parent_is_not_a_fixture_collision(self):
        existing = {Path('/etc/lighttpd')}
        result = subprocess.CompletedProcess([], 0, stdout=b'not-found\n')
        with patch.object(lighttpd.os.path, 'lexists', side_effect=existing.__contains__), \
                patch.object(lighttpd, 'systemctl', return_value=result) as systemctl, \
                patch.object(lighttpd.socket, 'socket'):
            lighttpd.fresh(masked=False)
        self.assertIn(lighttpd.LIGHTTPD, [call.args[-1] for call in systemctl.call_args_list])
        self.assertNotIn(Path('/etc/lighttpd'), lighttpd.CONFIG.parents)

    def test_unrelated_dormant_binaries_are_not_fixture_collisions(self):
        existing = {Path('/usr/local/bin/tcd'), Path('/usr/local/bin/urfd')}
        result = subprocess.CompletedProcess([], 0, stdout=b'not-found\n')
        with patch.object(lighttpd.os.path, 'lexists', side_effect=existing.__contains__), \
                patch.object(lighttpd, 'systemctl', return_value=result) as systemctl, \
                patch.object(lighttpd.socket, 'socket'):
            lighttpd.fresh(masked=False)
        self.assertIn('tcd.service', [call.args[-1] for call in systemctl.call_args_list])

    def test_reports_exact_conflicting_path_even_for_a_dangling_symlink(self):
        with patch.object(lighttpd.os.path, 'lexists', side_effect=lambda p: p == lighttpd.WEB), \
                patch.object(lighttpd, 'systemctl') as systemctl:
            with self.assertRaisesRegex(hosted.CheckFailed, r'/var/www/html/urf'):
                lighttpd.fresh(masked=False)
        systemctl.assert_not_called()

    def test_prepare_runs_only_read_only_checks_before_mask(self):
        commands = []
        with patch.object(lighttpd, 'fresh', side_effect=lambda *, masked: commands.append(('fresh', masked))), \
                patch.object(lighttpd, 'systemctl', side_effect=lambda *argv: commands.append(argv)):
            lighttpd.prepare_packages()
        self.assertEqual(commands, [('fresh', False), ('mask', lighttpd.LIGHTTPD), ('fresh', True)])


class HostedPreflightDiagnosticsTests(unittest.TestCase):
    def test_prints_only_fixed_category_without_leaking_unexpected_details(self):
        class LateNativeBlock(RuntimeError):
            pass

        class Native:
            def __init__(self, error):
                self.error = error

            def apply(self):
                raise self.error

        api = SimpleNamespace(LateNativeBlock=LateNativeBlock, Native=Native)
        for reason, category in (
            ('Candidate check sandbox refused or failed', 'configuration checker'),
            ('Unexpected loaded systemd unit lifecycle', 'loaded systemd unit contract'),
            ('unexpected diagnostic with synthetic private data', 'other native preflight check'),
        ):
            with self.subTest(category=category), patch('builtins.print') as output:
                adapter = hosted.fixture_native(api, LateNativeBlock(reason))
                with self.assertRaisesRegex(LateNativeBlock, reason):
                    adapter.apply()
                output.assert_called_once_with(f'Hosted synthetic fixture refused before writes: {category}', flush=True)
