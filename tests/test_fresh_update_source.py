"""Issue #35: explain why the fresh opt-in cannot read the installer revision."""
from importlib import import_module
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load():
    with patch.object(sys, 'path', [str(ROOT / 'installer'), *sys.path]):
        return import_module('fresh_update_source'), import_module('approved_updates')


class CurrentRevisionTests(unittest.TestCase):
    def setUp(self):
        self.source, self.updater = load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.parent = base / 'work'
        self.parent.mkdir()
        self.repo = base / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        (self.repo / 'setup.sh').write_text('#!/bin/sh\n')
        self.git('add', 'setup.sh')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '-q', '-m', 'fixture')
        self.head = self.git('rev-parse', 'HEAD')

    def git(self, *args):
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(self.parent), 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_CONFIG_GLOBAL': '/dev/null'}
        return subprocess.run(['/usr/bin/git', *args], cwd=self.repo, env=env, capture_output=True,
                              check=True, text=True).stdout.strip()

    def revision(self, checkout=None):
        return self.source.current_revision(checkout or self.repo, parent=self.parent)

    def test_own_clone_returns_head(self):
        self.assertEqual(self.revision(), self.head)

    def test_copy_without_git_metadata_is_explained_before_running_git(self):
        copy = self.parent.parent / 'copy'
        copy.mkdir()
        with patch.object(self.updater, 'GitRepository') as git, \
                self.assertRaisesRegex(self.updater.Blocked, 'is not a Git clone.*without sudo'):
            self.revision(copy)
        git.assert_not_called()

    def test_checkout_owned_by_another_account_is_explained_before_running_git(self):
        other = os.geteuid() + 1
        # CI runs this suite as root, so the fixture checkout is root-owned and
        # would take the root-administered-clone path; this test covers the
        # ordinary foreign-owner explanation, so rule that path out.
        with patch.object(self.source.os, 'geteuid', return_value=other), \
                patch.object(self.source, 'root_owned_clone', return_value=False), \
                patch.object(self.updater, 'GitRepository') as git, \
                self.assertRaisesRegex(self.updater.Blocked,
                                       r'is owned by .* but setup is running as .*without sudo'):
            self.revision()
        git.assert_not_called()

    def test_git_ownership_refusal_is_actionable_and_not_bypassed(self):
        # Git's own test hook makes it treat the checkout as foreign. The
        # installer must not add safe.directory; it must explain the refusal.
        original = self.updater.GitRepository.__init__

        def foreign(repo, *args, **kwargs):
            original(repo, *args, **kwargs)
            repo.env['GIT_TEST_ASSUME_DIFFERENT_OWNER'] = '1'
            self.assertNotIn('safe.directory', ' '.join(repo.options))

        with patch.object(self.updater.GitRepository, '__init__', foreign), \
                self.assertRaisesRegex(self.updater.Blocked,
                                       r'Cannot read the installer revision from .*Git rev-parse.*without sudo'):
            self.revision()


class RootOwnedCloneTests(CurrentRevisionTests):
    """Issue #35: a sudo git clone (e.g. in /opt) is read by root after elevation.

    Unprivileged tests stand in the current UID for root via ``owner``.
    """

    def setUp(self):
        super().setUp()
        self.uid = os.geteuid()
        self.tighten()
        trusted = patch.object(self.updater, 'trusted_parents')
        trusted.start()
        self.addCleanup(trusted.stop)

    def tighten(self):
        # Match a sudo git clone (umask 022); the fixture's umask may differ.
        for path in (self.repo / '.git', *(self.repo / '.git').rglob('*')):
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & ~0o022)

    def git(self, *args):
        output = super().git(*args)
        if hasattr(self, 'uid'):
            self.tighten()
        return output

    def head_of(self):
        with patch.object(self.updater, 'GitRepository') as git:
            revision = self.source.root_clone_head(self.repo, owner=self.uid)
        git.assert_not_called()
        return revision

    def test_detects_root_owned_clone(self):
        self.assertTrue(self.source.root_owned_clone(self.repo, owner=self.uid))
        self.assertFalse(self.source.root_owned_clone(self.repo, owner=self.uid + 1))

    def test_untrusted_parents_are_not_root_owned_clones(self):
        with patch.object(self.updater, 'trusted_parents', side_effect=self.updater.Blocked('parent')):
            self.assertFalse(self.source.root_owned_clone(self.repo, owner=self.uid))

    def test_writable_git_dir_is_not_a_root_owned_clone(self):
        (self.repo / '.git').chmod(0o777)
        self.addCleanup((self.repo / '.git').chmod, 0o755)
        self.assertFalse(self.source.root_owned_clone(self.repo, owner=self.uid))

    def test_reads_loose_branch_head_without_running_git(self):
        self.assertEqual(self.head_of(), self.head)

    def test_reads_packed_branch_head(self):
        self.git('pack-refs', '--all', '--prune')
        self.assertEqual(self.head_of(), self.head)

    def test_reads_detached_head(self):
        self.git('checkout', '-q', '--detach')
        self.assertEqual(self.head_of(), self.head)

    def test_rejects_escaping_or_unsafe_refs(self):
        head = self.repo / '.git' / 'HEAD'
        for value in ('ref: refs/heads/../../config\n', 'ref: refs/tags/v1\n', 'not a sha\n'):
            with self.subTest(value=value):
                head.write_text(value)
                with self.assertRaises(self.updater.Blocked):
                    self.head_of()

    def test_rejects_symlinked_or_foreign_metadata(self):
        ref = self.repo / '.git' / 'refs' / 'heads' / self.git('branch', '--show-current')
        target = self.parent / 'elsewhere'
        target.write_text(self.head + '\n')
        ref.unlink()
        ref.symlink_to(target)
        with self.assertRaises(self.updater.Blocked):
            self.head_of()
        with self.assertRaises(self.updater.Blocked):
            self.source.root_clone_head(self.repo, owner=self.uid + 1)

    def test_unprivileged_setup_uses_metadata_for_root_owned_clone(self):
        with patch.object(self.source, 'root_owned_clone', return_value=True), \
                patch.object(self.source, 'root_clone_head', return_value=self.head) as head, \
                patch.object(self.source.os, 'geteuid', return_value=self.uid or 1000):
            self.assertEqual(self.revision(), self.head)
        head.assert_called_once_with(self.repo)

    def test_root_setup_still_uses_hardened_git(self):
        with patch.object(self.source, 'root_owned_clone') as detect, \
                patch.object(self.source.os, 'geteuid', return_value=0), \
                patch.object(self.source, 'require_owned_clone'):
            self.assertEqual(self.revision(), self.head)
        detect.assert_not_called()


class ElevatedSnapshotTests(unittest.TestCase):
    def launch(self, root_owned):
        with patch.object(sys, 'path', [str(ROOT / 'installer'), *sys.path]):
            wizard = import_module('wizard')
            source = import_module('fresh_update_source')
            updater = import_module('approved_updates')
        calls = []

        class Stop(Exception):
            pass

        def snapshot(checkout, revision, identity=None):
            calls.append(identity)
            raise Stop

        with patch.object(wizard.os, 'geteuid', return_value=0), \
                patch.object(source, 'root_owned_clone', return_value=root_owned), \
                patch.object(source, 'snapshot', snapshot), \
                patch.object(updater, 'trusted_parents') as trusted, self.assertRaises(Stop):
            wizard.run_approved_snapshot(['--install'], 'a' * 40, Path('k'), identity=(1000, 1000))
        return calls[0], trusted

    def test_sudo_clone_is_read_by_root_git(self):
        identity, trusted = self.launch(True)
        self.assertIsNone(identity)
        trusted.assert_called_once()

    def test_user_clone_is_still_read_as_login_user(self):
        identity, trusted = self.launch(False)
        self.assertEqual(identity, (1000, 1000))
        trusted.assert_not_called()


if __name__ == '__main__':
    unittest.main()
