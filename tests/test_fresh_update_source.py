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
        with patch.object(self.source.os, 'geteuid', return_value=other), \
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


if __name__ == '__main__':
    unittest.main()
