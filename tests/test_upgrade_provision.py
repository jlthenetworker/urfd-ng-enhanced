"""Unprivileged tests for trusted helper and release-bundle provisioning."""
import grp
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / 'installer'))
        self.addCleanup(sys.path.remove, str(ROOT / 'installer'))
        import upgrade_provision as provision
        self.upgrade = provision
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.host = Path(tmp)
        self.source = self.host / 'trusted'
        shutil.copytree(ROOT / 'installer', self.source / 'installer', ignore=shutil.ignore_patterns('__pycache__'))
        for path in self.source.rglob('*'):
            if path.is_file():
                path.chmod(0o644)
        (self.host / 'usr/local/lib').mkdir(parents=True)
        (self.host / 'etc/systemd/system').mkdir(parents=True)
        for directory in self.host.rglob('*'):
            directory.chmod(0o755)
        self.enterContext(patch.multiple(provision, _INSTALL_ROOT=self.host,
                                         _OWNER=os.geteuid(), _GROUP=os.getegid()))
        self.enterContext(patch.object(provision, '_prerequisites'))
        self.users, self.groups = {}, {}
        self.enterContext(patch.object(pwd, 'getpwnam', side_effect=self.users.__getitem__))
        self.enterContext(patch.object(pwd, 'getpwall', side_effect=lambda: list(self.users.values())))
        self.enterContext(patch.object(grp, 'getgrnam', side_effect=self.groups.__getitem__))
        self.enterContext(patch.object(grp, 'getgrgid', side_effect=lambda gid: {
            group.gr_gid: group for group in self.groups.values()}[gid]))
        self.enterContext(patch.object(os, 'getgrouplist', side_effect=lambda _, gid: [gid]))
        self.account_command = Mock(side_effect=self.useradd)
        self.enterContext(patch.object(subprocess, 'run', self.account_command))
        self.helper = self.host / 'usr/local/lib/urfd-ng/approved_updates.py'
        self.unit = self.host / 'etc/systemd/system/urf-approved-update.timer'

    def useradd(self, command, **_):
        name = command[-1]
        self.assertEqual(command[0], '/usr/sbin/useradd')
        self.assertTrue({'--system', '--user-group', '--no-create-home', '/usr/sbin/nologin'} <= set(command))
        self.assertNotIn(name, self.users)
        self.add_identity(name)
        return subprocess.CompletedProcess(command, 0)

    def add_identity(self, name, shell='/usr/sbin/nologin'):
        uid = 101 + len(self.users)
        self.users[name] = pwd.struct_passwd((name, '!', uid, uid, '', '/nonexistent', shell))
        self.groups[name] = grp.struct_group((name, 'x', uid, []))

    def test_preflight_does_not_change_host_and_provision_reuses_exact_install(self):
        self.upgrade.preflight(self.source)
        self.account_command.assert_not_called()
        self.assertFalse(self.helper.parent.exists())
        self.assertFalse(self.unit.exists())
        self.upgrade.provision(self.source)
        self.assertEqual(set(self.users), {'urf-update-build', 'urf-update-git'})
        original = self.helper.stat()
        self.assertEqual((original.st_uid, original.st_gid, stat.S_IMODE(original.st_mode)),
                         (os.geteuid(), os.getegid(), 0o644))
        self.assertEqual(self.helper.read_bytes(), (ROOT / 'installer/approved_updates.py').read_bytes())
        self.assertEqual(self.unit.read_bytes(), (ROOT / 'installer/systemd' / self.unit.name).read_bytes())
        self.upgrade.provision(self.source)
        self.assertEqual(self.account_command.call_count, 2)
        self.assertEqual(self.helper.stat().st_ino, original.st_ino)
        self.assertEqual(self.helper.stat().st_mtime_ns, original.st_mtime_ns)

    def test_unsafe_source_unit_is_refused_before_any_changes(self):
        source = self.source / 'installer/systemd' / self.unit.name
        source.chmod(0o666)
        with self.assertRaisesRegex(self.upgrade.Refused, self.unit.name):
            self.upgrade.provision(self.source)
        self.account_command.assert_not_called()
        self.assertFalse(self.helper.parent.exists())

    def test_partial_provision_retry_only_creates_missing_files(self):
        install = self.upgrade._install

        def interrupt(path, data):
            if path == self.unit:
                raise OSError('interrupted before installing timer')
            install(path, data)

        with patch.object(self.upgrade, '_install', side_effect=interrupt), self.assertRaises(self.upgrade.Refused):
            self.upgrade.provision(self.source)
        helper = self.helper.stat()
        self.assertFalse(self.unit.exists())
        with patch.object(self.upgrade, '_install', wraps=install) as resumed:
            self.upgrade.provision(self.source)
        resumed.assert_called_once()
        self.assertEqual(resumed.call_args.args[0], self.unit)
        self.assertEqual(self.helper.stat().st_ino, helper.st_ino)
        self.assertEqual(self.account_command.call_count, 2)

    def test_abrupt_exit_on_either_side_of_publication_can_resume(self):
        self.add_identity('urf-update-git')
        self.add_identity('urf-update-build')
        self.helper.parent.mkdir(mode=0o755)
        real_link = os.link
        for published in (False, True):
            with self.subTest(published=published):
                self.helper.unlink(missing_ok=True)

                def interrupted(*args, **kwargs):
                    if published:
                        real_link(*args, **kwargs)
                    os._exit(29)

                child = os.fork()
                if child == 0:
                    try:
                        with patch.object(os, 'link', side_effect=interrupted):
                            self.upgrade.provision(self.source)
                    except BaseException:
                        import traceback
                        traceback.print_exc()
                    finally:
                        os._exit(30)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 29)
                self.assertEqual(list(self.helper.parent.iterdir()), [self.helper] if published else [])
                stamp = self.helper.stat() if published else None
                self.upgrade.preflight(self.source)
                self.upgrade.provision(self.source)
                self.assertEqual(self.helper.stat().st_nlink, 1)
                if stamp:
                    self.assertTrue(os.path.samestat(stamp, self.helper.stat()))
                # Reset the other destinations so the next attempt starts at the first helper.
                for path in (*self.helper.parent.iterdir(), *self.unit.parent.iterdir()):
                    if path != self.helper:
                        path.unlink()

    def test_resume_refuses_ambiguous_staging_entries_and_hard_links(self):
        self.upgrade.provision(self.source)
        extra = self.helper.parent / '.updater-unknown'
        os.link(self.helper, extra)
        with self.assertRaisesRegex(self.upgrade.Refused, 'Unexpected entry'):
            self.upgrade.provision(self.source)
        self.assertTrue(os.path.samestat(extra.stat(), self.helper.stat()))
        alias = self.host / 'extra-link'
        extra.rename(alias)
        with self.assertRaisesRegex(self.upgrade.Refused, 'Unsafe updater file'):
            self.upgrade.provision(self.source)
        self.assertEqual(self.helper.stat().st_nlink, 2)

    def test_mismatched_existing_unit_is_not_replaced(self):
        self.unit.write_bytes(b'local unit')
        self.unit.chmod(0o644)
        with self.assertRaisesRegex(self.upgrade.Refused, 'differs.*nothing will overwrite'):
            self.upgrade.provision(self.source)
        self.assertEqual(self.unit.read_bytes(), b'local unit')
        self.assertFalse(self.helper.parent.exists())
        self.account_command.assert_not_called()

    def test_symlinked_install_parent_is_not_followed(self):
        self.helper.parent.symlink_to(self.source / 'installer')
        with self.assertRaisesRegex(self.upgrade.Refused, 'Unsafe directory'):
            self.upgrade.provision(self.source)
        self.assertTrue(self.helper.parent.is_symlink())
        self.account_command.assert_not_called()

    def test_existing_login_account_blocks_even_when_other_account_is_missing(self):
        name = 'urf-update-build'
        self.add_identity(name, '/bin/bash')
        with self.assertRaisesRegex(self.upgrade.Refused, name + '.*non-login shell'):
            self.upgrade.provision(self.source)
        self.assertFalse(self.helper.parent.exists())
        self.account_command.assert_not_called()

    def test_matching_existing_account_is_kept_when_other_account_is_created(self):
        name = 'urf-update-build'
        self.add_identity(name)
        original = self.users[name]
        self.upgrade.provision(self.source)
        self.account_command.assert_called_once()
        self.assertEqual(self.account_command.call_args.args[0][-1], 'urf-update-git')
        self.assertIs(self.users[name], original)


class PrerequisiteTests(unittest.TestCase):
    def test_missing_build_dependencies_have_an_actionable_error(self):
        with patch.object(sys, 'path', [str(ROOT / 'installer'), *sys.path]):
            import upgrade_provision as provision
        with patch.object(os, 'geteuid', return_value=0), \
                patch.object(Path, 'is_dir', return_value=True), \
                patch.object(Path, 'is_file', return_value=True), \
                patch.object(os, 'access', return_value=True), \
                patch.object(os, 'stat', return_value=os.stat_result((0o100755, 0, 0, 1, 0, 0, 0, 0, 0, 0))), \
                patch.object(provision.ctypes, 'CDLL'), \
                patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(['pkg-config'], 1)):
            with self.assertRaisesRegex(provision.Refused, 'development packages.*libwebsockets-dev'):
                provision._prerequisites([])


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.tmp / 'source'
        shutil.copytree(ROOT / 'installer', self.source / 'installer', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(ROOT / 'supervisor', self.source / 'supervisor')
        # Integration fixtures for the parent-owned entry point and supervisor helper.
        (self.source / 'upgrade-existing.py').write_text('print("synthetic launcher")\n')
        (self.source / 'installer/legacy_supervisor_upgrade.py').write_text('# synthetic migration\n')
        shutil.copy(ROOT / 'LICENSE', self.source / 'LICENSE')
        self.key = self.source / 'do-not-include-private-key'
        self.keygen = '/usr/bin/ssh-keygen'
        subprocess.run([self.keygen, '-q', '-t', 'ed25519', '-N', '', '-C', 'not for distribution',
                        '-f', self.key], check=True, timeout=10)
        self.public = self.key.with_suffix('.pub')
        self.fingerprint = subprocess.check_output([self.keygen, '-l', '-E', 'sha256', '-f', self.public],
                                                    text=True, timeout=10).split()[1]
        self.candidate, self.approval = 'a' * 40, 'b' * 40
        self.out = self.tmp / 'upgrade.tar.gz'

    def build(self, *, key=None, fingerprint=None, candidate=None, approval=None, output=None):
        return subprocess.run([sys.executable, '-I', '-B', ROOT / 'scripts/build-upgrade-bundle.py',
                               '--source', self.source, '--publisher-key', key or self.public,
                               '--fingerprint', fingerprint or self.fingerprint,
                               '--candidate', candidate or self.candidate, '--approval', approval or self.approval,
                               '--output', output or self.out], capture_output=True, text=True, timeout=20)

    def test_archive_is_reproducible_and_only_contains_reviewed_payload_and_public_pin(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        second = self.tmp / 'different-name.tar.gz'
        result = self.build(output=second)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.out.read_bytes(), second.read_bytes())
        with tarfile.open(self.out) as archive:
            members = {member.name.removeprefix('urfd-ng-upgrade/'): member
                       for member in archive.getmembers() if not member.isdir()}
            self.assertEqual(set(members), {'upgrade-existing.py', 'upgrade-release.json',
                'upgrade-publisher.pub', 'LICENSE', 'installer/upgrade_provision.py', 'installer/upgrade_web_check.py',
                'installer/legacy_supervisor_upgrade.py', 'installer/approved_updates.py',
                'installer/approved_update_git.py', 'installer/approved_update_identity.py',
                'installer/approved_update_transaction.py', 'installer/approved_update_sandbox.py',
                'installer/approved_update_lighttpd.py', 'installer/maintenance.py',
                'installer/wizard.py', 'installer/configure.py', 'installer/https_setup.py',
                'installer/systemd/urf-approved-update.service', 'installer/systemd/urf-approved-update.timer',
                'supervisor/urf-config-supervisor.py', 'supervisor/activation-engine.py',
                'supervisor/urf-config-supervisor.service'})
            self.assertTrue(all(member.isfile() for member in members.values()))
            release = archive.extractfile(members['upgrade-release.json'])
            assert release is not None
            self.assertEqual(json.load(release), {'format': 1, 'candidate': self.candidate,
                                                  'approval': self.approval, 'fingerprint': self.fingerprint})
            public = archive.extractfile(members['upgrade-publisher.pub'])
            assert public is not None
            self.assertEqual(public.read(), b' '.join(self.public.read_bytes().split()[:2]) + b'\n')

    def test_private_key_wrong_fingerprint_and_noncanonical_ids_are_refused_before_output(self):
        attempts = (({'key': self.key}, 'public key'),
                    ({'fingerprint': 'SHA256:' + 'A' * 43}, 'fingerprint'),
                    ({'candidate': self.candidate.upper()}, 'commit'),
                    ({'approval': 'short'}, 'tag'), ({'approval': '0' * 40}, 'tag'))
        for kwargs, expected in attempts:
            with self.subTest(expected=expected):
                result = self.build(**kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertFalse(self.out.exists())
