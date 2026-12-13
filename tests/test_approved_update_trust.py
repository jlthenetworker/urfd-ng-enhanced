"""Regression tests for operator key pins and dedicated sandbox identities."""
import hashlib
import base64
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'installer'))
import approved_updates as au


class PublisherKeyTests(unittest.TestCase):
    def test_expected_fingerprint_is_checked_against_the_pinned_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / name for name in ('publisher', 'replacement')]
            for path in paths:
                subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', path],
                               check=True, timeout=15, capture_output=True)
            selected = paths[0].with_suffix('.pub')
            blob = base64.b64decode(selected.read_bytes().split()[1])
            expected = 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')
            self.assertTrue(au.public_key(selected, expected_fingerprint=expected).startswith('ssh-ed25519 '))
            selected.write_bytes(paths[1].with_suffix('.pub').read_bytes())
            with self.assertRaisesRegex(au.Blocked, 'fingerprint'):
                au.public_key(selected, expected_fingerprint=expected)


class IdentityTests(unittest.TestCase):
    def test_accounts_require_separate_identities_and_no_login_or_extra_groups(self):
        import approved_update_identity as ids
        a = SimpleNamespace(pw_name=ids.GIT, pw_uid=100, pw_gid=300, pw_shell='/usr/sbin/nologin')
        b = SimpleNamespace(pw_name=ids.BUILD, pw_uid=101, pw_gid=301, pw_shell='/usr/sbin/nologin')
        accounts = {a.pw_name: a, b.pw_name: b}
        groups = {300: SimpleNamespace(gr_name=ids.GIT, gr_mem=[]),
                  301: SimpleNamespace(gr_name=ids.BUILD, gr_mem=[])}
        with patch.object(ids.pwd, 'getpwnam', side_effect=accounts.__getitem__), \
                patch.object(ids.pwd, 'getpwall', return_value=[a, b]), \
                patch.object(ids.grp, 'getgrgid', side_effect=groups.__getitem__), \
                patch.object(ids.os, 'getgrouplist', side_effect=lambda _, gid: [gid]):
            self.assertEqual(ids.account(ids.GIT), (100, 300))
            self.assertEqual(ids.account(ids.BUILD), (101, 301))
            b.pw_uid = 100
            with self.assertRaises(ids.Refused):
                ids.account(ids.GIT)
            b.pw_uid = 101
            b.pw_shell = '/bin/bash'
            with self.assertRaises(ids.Refused):
                ids.account(ids.BUILD)
            b.pw_shell = '/usr/sbin/nologin'
            with patch.object(ids.os, 'getgrouplist', return_value=[300, 1]):
                with self.assertRaises(ids.Refused):
                    ids.account(ids.GIT)


class BootstrapRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = au.State(Path(self.tmp.name) / 'updates', owner=os.geteuid(),
                              verify_ancestors=False)
        self.anchor, self.revision, self.approval = '1' * 40, '2' * 40, '3' * 40
        key = Path(self.tmp.name) / 'publisher'
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key],
                       check=True, timeout=15, capture_output=True)
        self.pin = au.public_key(key.with_suffix('.pub'))
        self.backup, self.digest = 'approved-update-lighttpd-backup-abcdefgh', '4' * 64
        self.receipt = '5' * 64
        self.inspection = 'restored'
        self.candidate = SimpleNamespace(sha=self.revision, approval=self.approval,
                                         extract=lambda: Path(self.tmp.name))
        self.native = SimpleNamespace(ready=lambda _: None, bootstrap=self.bootstrap,
                                      inspect_bootstrap_recovery=self.inspect)
        self.worker = au.Worker(self.state, SimpleNamespace(discover=self.discover), None,
                                lighttpd=self.native)

    def discover(self, work, anchor, pin, *, verified):
        self.assertEqual((anchor, pin), (self.anchor, self.pin))
        verified('7', self.approval)
        return self.candidate

    def bootstrap(self, tree, fd, candidate, *, backup_ready):
        backup_ready(self.backup, self.digest)
        self.assertEqual(self.state.read('bootstrap.json')[0]['backup_digest'], self.digest)
        raise RuntimeError('simulated worker interruption after a durable snapshot')

    def inspect(self, revision, backup, digest):
        self.assertEqual((revision, backup, digest), (self.revision, self.backup, self.digest))
        return self.inspection

    def interrupt(self):
        with self.assertRaisesRegex(au.Blocked, 'inspect'):
            self.worker.bootstrap_lighttpd(self.anchor, self.pin, self.revision, self.approval)

    def test_only_explicitly_verified_restoration_clears_journal_and_retires_revision(self):
        self.interrupt()
        with self.assertRaises(au.Blocked):
            self.worker.recover_lighttpd(self.revision, self.approval, 'installed')
        self.assertIsNotNone(self.state.read('bootstrap.json')[0])
        self.assertEqual(self.worker.recover_lighttpd(self.revision, self.approval, 'restored'), 'restored')
        self.assertIsNone(self.worker.policy())
        self.assertIsNone(self.state.read('bootstrap.json')[0])
        self.assertEqual(self.worker.approval_floor()['approval'], self.approval)
        with self.assertRaisesRegex(au.Blocked, 'will not be retried'):
            self.worker.bootstrap_lighttpd(self.anchor, self.pin, self.revision, self.approval)

    def test_completed_receipt_can_be_adopted_only_for_exact_recorded_approval(self):
        self.interrupt()
        self.inspection = self.receipt
        with self.assertRaises(au.Blocked):
            self.worker.recover_lighttpd(self.revision, '6' * 40, 'installed')
        self.assertEqual(self.worker.recover_lighttpd(self.revision, self.approval, 'installed'), 'installed')
        policy = self.worker.policy()
        self.assertEqual((policy['installed'], policy['receipt'], policy['mode']),
                         (self.revision, self.receipt, 'manual'))
        self.assertIsNone(self.state.read('bootstrap.json')[0])
