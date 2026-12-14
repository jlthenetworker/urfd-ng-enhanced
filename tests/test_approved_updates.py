import fcntl
from functools import partial
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from threading import Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from approved_update_fixture import approve_fixture

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'installer'))


def command(*args, cwd):
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(cwd), 'LC_ALL': 'C',
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_ALLOW_PROTOCOL': 'file'}
    return subprocess.run(args, cwd=cwd, env=env, check=True, text=True,
                          capture_output=True).stdout.strip()


def signed_repo(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    key = repo / 'key'
    command('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key), cwd=repo)

    def git(*args):
        return command('git', *args, cwd=repo)

    git('init', '--quiet', '--initial-branch=main', '--object-format=sha1', '--template=')
    for name, value in [('user.name', 'Release test'), ('user.email', 'test@example.test'),
                        ('gpg.format', 'ssh'), ('user.signingkey', str(key)), ('core.hooksPath', '/dev/null')]:
        git('config', name, value)

    def commit(content):
        (repo / 'update.sh').write_text(content)
        (repo / 'update.sh').chmod(0o755)
        git('add', '--', 'update.sh')
        git('commit', '-qm', content)
        return git('rev-parse', 'HEAD')

    base = commit('installed')
    tip = commit('approved')
    pub = Path(f'{key}.pub')
    return repo, pub, git, commit, base, tip


class GitTests(unittest.TestCase):
    def setUp(self):
        import approved_updates as au
        self.au = au
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.repo, self.pub, self.git, self.commit, self.base, self.tip = signed_repo(self.root)
        self.approve = partial(approve_fixture, self.git, self.repo)
        self.source = au.GitSource(self.repo.as_uri(), protocol='file')

    def discover(self, installed=None, pub=None):
        work = Path(tempfile.mkdtemp(dir=self.root, prefix='private-'))
        return self.source.discover(work, installed or self.base, self.au.public_key(pub or self.pub))

    def test_highest_annotated_tag_is_verified_and_extracted(self):
        self.approve('urf-update-10', 'approved')
        self.approve('urf-update-9', 'older', self.base)
        self.commit('unapproved push')
        self.git('tag', 'urf-update-11')
        # Real verification must not honor ambient configuration or injected options.
        with patch.dict(os.environ, {'GIT_DIR': '/nonexistent', 'GIT_CONFIG_COUNT': '1',
                                     'GIT_CONFIG_KEY_0': 'protocol.file.allow',
                                     'GIT_CONFIG_VALUE_0': 'never'}):
            result = self.discover()
        self.assertEqual(result.sha, self.tip)
        tree = result.extract()
        self.assertEqual((tree / 'update.sh').read_text(), 'approved')
        self.assertEqual((tree / 'update.sh').stat().st_mode & 0o777, 0o700)
        self.assertFalse((tree / '.git').exists())

    def test_unsigned_highest_tag_blocks_instead_of_falling_back(self):
        self.approve('urf-update-1', 'approved')
        self.git('tag', '-a', '-m', 'unsigned', 'urf-update-2')
        with self.assertRaisesRegex(self.au.Blocked, 'SSH-signed'):
            self.discover()

    def test_signed_approval_requires_one_canonical_source_sha256_field(self):
        for message in ('No inventory', 'Source-SHA256: ' + 'a' * 63,
                        'Source-SHA256: ' + 'A' * 64, 'Source-SHA256: ' + 'z' * 64,
                        'Source-SHA256:  ' + 'a' * 64, 'source-sha256: ' + 'a' * 64,
                        'Source-SHA256: ' + 'a' * 64 + '\n\nSource-SHA256: ' + 'b' * 64):
            with self.subTest(message=message):
                self.git('tag', '-s', '-f', '--cleanup=verbatim', '-m', message + '\n', 'urf-update-1')
                work = Path(tempfile.mkdtemp(dir=self.root))
                approvals = []
                with self.assertRaisesRegex(self.au.Blocked, 'Source-SHA256'):
                    self.source.discover(work, self.base, self.au.public_key(self.pub),
                                         verified=lambda *args: approvals.append(args))
                self.assertEqual(approvals, [])

    def test_offline_checkout_requires_signed_inventory_beyond_valid_git_objects(self):
        def signed_inventory(path, mode, data):
            # Independent encoding of a one-file inventory. Each alternative
            # is an honest local signed tag, with no forged Git object ID.
            return hashlib.sha256(b'urfd-ng-approved-source-v1\0' + struct.pack('>II', 1, len(path))
                                  + path + mode + struct.pack('>Q', len(data)) + data).hexdigest()

        self.smart_http_source()
        for reason, digest in (
                ('path', signed_inventory(b'another.sh', b'100755', b'approved')),
                ('mode', signed_inventory(b'update.sh', b'100644', b'approved')),
                ('bytes', signed_inventory(b'update.sh', b'100755', b'changed!')),
                ('omission', hashlib.sha256(b'urfd-ng-approved-source-v1\0' + struct.pack('>I', 0)).hexdigest())):
            with self.subTest(reason=reason):
                self.git('tag', '-s', '-f', '-m', f'Source-SHA256: {digest}', 'urf-update-1')
                candidate = self.discover()
                with self.assertRaisesRegex(self.au.Blocked, 'Source-SHA256.*does not match'):
                    candidate.extract()
                self.assertFalse((candidate.repo.work / 'checkout').exists())

        digest = signed_inventory(b'update.sh', b'100755', b'approved')
        self.git('tag', '-s', '-f', '-m', f'Source-SHA256: {digest}', 'urf-update-1')
        self.assertEqual((self.discover().extract() / 'update.sh').read_bytes(), b'approved')

    def test_maintainer_digest_uses_exact_reviewed_commit_and_canonical_raw_inventory(self):
        files = {b'update.sh': (b'100755', b'approved'), b'.gitattributes': (b'100644', b'*.bin export-ignore\n'),
                 'z/é.bin'.encode(): (b'100644', b'\x00\xff\r\n'), b'z/a': (b'100644', b'')}
        for name, (_, data) in list(files.items())[1:]:
            path = self.repo / name.decode()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            self.git('add', '--', name.decode())
        reviewed = self.commit('approved')
        self.commit('newer, not reviewed')
        (self.repo / 'z/a').write_bytes(b'uncommitted')
        self.git('add', '--', 'z/a')
        canonical = b'urfd-ng-approved-source-v1\0' + struct.pack('>I', len(files))
        for name, (mode, data) in sorted(files.items()):
            canonical += struct.pack('>I', len(name)) + name + mode + struct.pack('>Q', len(data)) + data
        expected = 'Source-SHA256: ' + hashlib.sha256(canonical).hexdigest()
        args = (sys.executable, '-I', '-B', str(ROOT / 'installer/approved_update_digest.py'),
                '--repo', str(self.repo))
        result = subprocess.run((*args, reviewed), cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, expected + '\n')
        self.git('tag', '-s', '-m', result.stdout, 'urf-update-1', reviewed)
        self.smart_http_source()
        tree = self.discover().extract()
        self.assertEqual({p.relative_to(tree).as_posix().encode() for p in tree.rglob('*') if p.is_file()},
                         files.keys())
        for name, (mode, data) in files.items():
            path = tree / name.decode()
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if mode == b'100755' else 0o600)

        for invalid_ref in ('HEAD', reviewed[:12], self.git('rev-parse', 'refs/tags/urf-update-1')):
            result = subprocess.run((*args, invalid_ref), cwd=self.root, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, '')

    def test_inventory_materializes_exact_path_bytes_in_a_non_utf8_locale(self):
        (self.repo / 'é').write_bytes(b'fixture')
        self.git('add', '--', 'é')
        self.commit('UTF-8 path')
        self.approve('urf-update-1', 'Source path bytes')
        probe = r'''
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, sys.argv[1])
from approved_updates import GitSource, public_key

repo, base, key = Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4])
assert sys.getfilesystemencoding() == 'ascii'
with tempfile.TemporaryDirectory(dir=repo.parent) as temp:
    candidate = GitSource(repo.as_uri(), protocol='file').discover(Path(temp), base, public_key(key))
    with open(os.fsencode(candidate.extract()) + b'/\xc3\xa9', 'rb') as source:
        assert source.read() == b'fixture'
'''
        result = subprocess.run((sys.executable, '-I', '-B', '-X', 'utf8=0', '-c', probe,
                                 str(ROOT / 'installer'), str(self.repo), self.base, str(self.pub)),
                                env={**os.environ, 'LC_ALL': 'C'}, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_approval_numbers_sort_numerically_without_silently_ignoring_long_numbers(self):
        self.approve('urf-update-99', 'old approval', self.base)
        self.approve('urf-update-000100000000000000000000', 'new approval')
        self.assertEqual(self.discover().sha, self.tip)

    def test_ambiguous_highest_numeric_approval_is_rejected(self):
        self.approve('urf-update-2', 'first announcement')
        self.approve('urf-update-02', 'second announcement')
        with self.assertRaisesRegex(self.au.Blocked, 'Ambiguous'):
            self.discover()

    def test_wrong_signer_rejected(self):
        self.approve('urf-update-1', 'approved')
        wrong = self.root / 'wrong'
        command('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(wrong), cwd=self.root)
        with self.assertRaisesRegex(self.au.Blocked, 'pinned SSH key'):
            self.discover(pub=Path(f'{wrong}.pub'))

    def test_nested_or_renamed_signed_tag_rejected(self):
        for kind in ('nested', 'renamed'):
            with self.subTest(kind=kind):
                self.approve('original', 'approved', force=True)
                if kind == 'nested':
                    self.git('tag', '-s', '-f', '-m', 'nested', 'urf-update-1', 'original')
                else:
                    self.git('update-ref', 'refs/tags/urf-update-1', 'original')
                with self.assertRaisesRegex(self.au.Blocked, 'direct SSH-signed'):
                    self.discover()

    def test_noop_and_rollback(self):
        self.approve('urf-update-1', 'approved', self.base)
        self.assertIsNone(self.discover())
        with self.assertRaisesRegex(self.au.Blocked, 'strict descendant'):
            self.discover(installed=self.tip)

    def test_symlinks_rejected_even_when_signed(self):
        (self.repo / 'link').symlink_to('update.sh')
        self.git('add', '--', 'link')
        self.commit('with a link')
        with self.assertRaises(subprocess.CalledProcessError) as denied:
            self.approve('urf-update-1', 'unsupported link')
        self.assertIn('Unsafe update tree', denied.exception.stderr)
        self.git('tag', '-s', '-m', 'Source-SHA256: ' + '0' * 64, 'urf-update-1')
        with self.assertRaisesRegex(self.au.Blocked, 'Unsafe update tree'):
            self.discover()

    def test_control_characters_in_tree_paths_are_rejected(self):
        name = 'multi\nline'
        (self.repo / name).write_text('test')
        self.git('add', '--', name)
        self.commit('with an unsafe path')
        with self.assertRaises(subprocess.CalledProcessError) as denied:
            self.approve('urf-update-1', 'unsupported path')
        self.assertIn('Unsafe update tree', denied.exception.stderr)
        self.git('tag', '-s', '-m', 'Source-SHA256: ' + '0' * 64, 'urf-update-1')
        with self.assertRaisesRegex(self.au.Blocked, 'Unsafe update tree'):
            self.discover()

    def test_archive_attributes_never_change_extracted_blobs(self):
        (self.repo / '.gitattributes').write_text('update.sh export-ignore filter=untrusted\n')
        self.git('add', '--', '.gitattributes')
        self.commit('exact bytes despite attributes')
        self.approve('urf-update-1', 'approved')
        self.assertEqual((self.discover().extract() / 'update.sh').read_text(),
                         'exact bytes despite attributes')

    def smart_http_source(self, *, advertised_extra=b'', after_upload=lambda: None):
        repo = self.repo

        def upload(*args, data=b''):
            return subprocess.run(['/usr/bin/git', 'upload-pack', '--stateless-rpc', *args, str(repo)],
                                  input=data, capture_output=True, check=True, timeout=10).stdout

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def reply(self, kind, data):
                self.send_response(200)
                self.send_header('Content-Type', 'application/x-git-upload-pack-' + kind)
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # An oversized response is expected to be cut off by the receiver.

            def do_GET(self):
                assert self.path == '/test.git/info/refs?service=git-upload-pack'
                self.reply('advertisement', b'001e# service=git-upload-pack\n0000'
                           + upload('--advertise-refs') + advertised_extra)

            def do_POST(self):
                assert self.path == '/test.git/git-upload-pack'
                data = self.rfile.read(int(self.headers['Content-Length']))
                response = upload(data=data)
                after_upload()
                self.reply('result', response)

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.source = self.au.GitSource(f'http://127.0.0.1:{server.server_port}/test.git', protocol='http',
                                        git_identity=(os.geteuid(), os.getegid()))

    def test_smart_http_pack_is_verified_and_extracted_offline(self):
        self.approve('urf-update-1', 'approved')
        self.smart_http_source()
        with patch.object(self.au.GitRepository, 'git', side_effect=AssertionError('host Git called')):
            candidate = self.discover()
            self.assertEqual(list(candidate.repo.work.iterdir()), [])  # No host object storage.
            self.assertEqual((candidate.extract() / 'update.sh').read_text(), 'approved')
        self.assertEqual(candidate.approval, self.git('rev-parse', 'urf-update-1'))
        self.assertEqual(candidate.tag, 'urf-update-1')

    def test_offline_boundary_drops_privileges_hides_host_and_denies_sockets(self):
        import approved_update_git as sandbox
        probe = '''
import ctypes, json, os, socket
try:
    socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
except PermissionError:
    denied = True
else:
    denied = False
print(json.dumps([os.getresuid(), os.getresgid(), os.getppid(),
                  ctypes.CDLL(None).prctl(39, 0, 0, 0, 0), denied,
                  [os.path.exists(path) for path in ('/home', '/run', '/etc', '/usr/local', '/proc')]]))
'''
        identity = (os.geteuid(), os.getegid())
        with (tempfile.TemporaryFile() as metadata,
              sandbox._sandbox(self.au.BWRAP, identity, 'objects', ()) as (argv, options)):
            # Run a trusted diagnostic through the exact same launcher, not candidate code.
            index = argv.index('/usr/bin/python3')
            argv[index - 1:] = ['--info-fd', str(metadata.fileno()), '--', '/usr/bin/python3',
                                '-I', '-B', '-S', '-c', probe]
            options['pass_fds'] += (metadata.fileno(),)
            result = subprocess.run(argv, stdout=subprocess.PIPE, timeout=10, check=True, **options)
            metadata.seek(0)
            namespaces = json.load(metadata)
        uids, gids, ppid, no_privs, denied, exposed = json.loads(result.stdout)
        self.assertEqual(uids, [sandbox.INNER_ID] * 3)
        self.assertEqual(gids, [sandbox.INNER_ID] * 3)
        self.assertEqual(ppid, 1)
        self.assertEqual(no_privs, 1)
        for name in ('net', 'pid'):
            self.assertNotEqual(namespaces[name + '-namespace'], os.stat('/proc/self/ns/' + name).st_ino)
        self.assertEqual(exposed, [False] * 5)
        self.assertTrue(denied)

    def test_smart_http_refuses_injected_root_identity(self):
        self.approve('urf-update-1', 'approved')
        self.smart_http_source()
        self.source.git_identity = (0, 0)
        with self.assertRaisesRegex(self.au.Blocked, 'non-root user and group'):
            self.discover()

    def test_smart_http_refuses_changed_blob_bytes_despite_valid_tag_and_blob_header(self):
        import approved_update_git as sandbox
        self.approve('urf-update-1', 'approved')
        self.smart_http_source()
        candidate = self.discover()
        actual_read = sandbox.ObjectReader.read

        def substitute_blob(reader, size):
            data = actual_read(reader, size)
            return b'altered!' if data == b'approved' else data

        with patch.object(sandbox.ObjectReader, 'read', substitute_blob):
            with self.assertRaisesRegex(self.au.Blocked, 'blob object does not match its expected ID'):
                candidate.extract()
        self.assertFalse((candidate.repo.work / 'checkout/update.sh').exists())

    def test_smart_http_proves_merged_ancestry_and_nested_tree(self):
        self.git('checkout', '-qb', 'side', self.base)
        folder = self.repo / 'nested'
        folder.mkdir()
        (folder / 'file').write_text('nested content\n')
        self.git('add', 'nested')
        self.git('commit', '-qm', 'side branch')
        side = self.git('rev-parse', 'HEAD')
        self.git('checkout', '-q', 'main')
        self.git('merge', '-qm', 'merge', 'side')
        self.approve('urf-update-1', 'approved')
        self.smart_http_source()
        tree = self.discover(installed=side).extract()
        self.assertEqual((tree / 'nested/file').read_text(), 'nested content\n')
        self.assertEqual((tree / 'update.sh').stat().st_mode & 0o777, 0o700)

    def test_https_discovery_fails_closed_without_bwrap(self):
        self.approve('urf-update-1', 'approved')
        self.smart_http_source()
        download = self.au.http_download

        def use_loopback(url, protocol, *args, **kwargs):
            self.assertEqual(protocol, 'https')
            return download(url, 'http', *args, **kwargs)

        self.source.protocol = 'https'
        with (patch.object(self.au, 'BWRAP', '/not-available/bwrap'),
              patch.object(self.au, 'http_download', use_loopback),
              patch.object(self.au.GitRepository, 'git', side_effect=AssertionError('host Git called'))):
            with self.assertRaisesRegex(self.au.Blocked, 'Offline Git sandbox'):
                self.discover()

    def test_smart_http_wrong_pin_is_refused_before_recording_approval(self):
        self.approve('urf-update-1', 'approved')
        self.smart_http_source()
        wrong = self.root / 'wrong'
        command('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(wrong), cwd=self.root)
        work = Path(tempfile.mkdtemp(dir=self.root, prefix='private-'))
        approvals = []
        with self.assertRaisesRegex(self.au.Blocked, 'pinned SSH key'):
            self.source.discover(work, self.base, self.au.public_key(Path(f'{wrong}.pub')),
                                 verified=lambda *args: approvals.append(args))
        self.assertEqual(approvals, [])

    def test_smart_http_tag_moved_during_pack_download_is_refused(self):
        self.approve('urf-update-1', 'approved')
        self.smart_http_source(after_upload=lambda: self.approve('urf-update-1', 'replacement', force=True))
        with self.assertRaisesRegex(self.au.Blocked, 'changed during fetch'):
            self.discover()

    def test_smart_http_oversized_advertisement_is_refused(self):
        self.approve('urf-update-1', 'approved')
        self.smart_http_source(advertised_extra=b'A' * (2 * 1024 * 1024))
        with self.assertRaisesRegex(self.au.Blocked, 'advertisement.*budget'):
            self.discover()

    def test_smart_http_oversized_pack_is_refused(self):
        (self.repo / 'bits').write_bytes(os.urandom(32 * 1024))
        self.git('add', 'bits')
        self.commit('large packed content')
        self.approve('urf-update-1', 'approved')
        self.smart_http_source()
        with patch.object(self.au, 'MAX_PACK_BYTES', 8192):
            with self.assertRaisesRegex(self.au.Blocked, 'pack.*budget'):
                self.discover()

    def test_systemd_client_accepts_download_sandbox(self):
        unit = self.root / 'download-test.service'
        unit.write_text('[Service]\n' + '\n'.join(self.au.HTTP_SANDBOX)
                        + '\nExecStart=/usr/bin/curl --version\n')
        result = subprocess.run(['/usr/bin/systemd-analyze', 'verify', '--man=no', unit],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('Unknown', result.stderr)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        import approved_updates as au
        self.au = au
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        repo, pub, self.git, self.commit, self.base, self.tip = signed_repo(self.root)
        self.approve = partial(approve_fixture, self.git, repo)
        self.approve('urf-update-1', 'approved')
        self.pin = au.public_key(pub)
        self.source = au.GitSource(repo.as_uri(), protocol='file')
        self.path = self.root / 'approved-update'
        self.state = au.State(self.path, owner=os.geteuid(), verify_ancestors=False)
        self.now = int(time.time())
        self.ready_error = None
        self.apply_error = None
        self.applied = []
        self.receipt_digest = '1' * 64
        self.next_receipt = '2' * 64
        self.receipt_available = True
        self.worker = au.Worker(self.state, self.source, self, clock=lambda: self.now)

    def receipt(self, *, create_lock=False):
        if create_lock:
            self.receipt_available = True
        if not self.receipt_available:
            raise self.au.Blocked('Native transaction lock is not present')
        return self.receipt_digest

    def ready(self, candidate):
        if self.ready_error:
            raise self.ready_error

    def apply(self, tree, worker_fd, candidate, expected_receipt, *, on_prepared):
        # The request lock must not be held during the maintenance boundary.
        with self.state.lock('request.lock', nonblocking=True):
            status = json.loads((self.path / 'status.json').read_text())
            assert status['phase'] == 'applying'
            assert not (self.path / 'request.json').exists()
        # A second worker still can't enter while applying.
        with self.assertRaises(self.au.Busy):
            self.worker.poll(apply=True)
        self.applied.append((tree / 'update.sh').read_text())
        assert expected_receipt == self.receipt_digest
        error = self.apply_error
        if error is not None and isinstance(error, self.au.LateNativeBlock):
            self.receipt_available = False  # The still-active native gate refuses the lock.
            raise error
        next_receipt = self.next_receipt or '6' * 64
        if next_receipt == self.receipt_digest:
            next_receipt = '7' * 64
        on_prepared('maintenance-backup-abcdefgh', 'c' * 64, next_receipt)
        self.assertEqual(self.worker.attempt()['checkpoint']['intended_receipt'], next_receipt)
        if error is not None:
            raise error
        self.receipt_digest = next_receipt
        return next_receipt if self.next_receipt is not None else None

    def inspect_update_recovery(self, revision, old_receipt, new_receipt, backup, digest):
        self.assertEqual((backup, digest), ('maintenance-backup-abcdefgh', 'c' * 64))
        self.assertEqual(old_receipt, '1' * 64)
        self.assertEqual(new_receipt, self.next_receipt)
        return self.receipt_digest

    def configure(self, mode='manual'):
        self.worker.configure(self.base, self.pin, mode)

    def queue(self, candidate, **extra):
        approval = self.git('rev-parse', 'refs/tags/urf-update-1')
        with self.state.lock('request.lock'):
            self.state.write('request.json', {'format': 1, 'candidate': candidate,
                                              'approval': approval, **extra})
            os.utime(self.path / 'request.json', (self.now, self.now))

    def test_manual_inventory_mismatch_blocks_before_native_apply_or_journal(self):
        self.git('tag', '-s', '-f', '-m', 'Source-SHA256: ' + '0' * 64, 'urf-update-1')
        self.configure()
        self.assertEqual(self.worker.poll(apply=False)['phase'], 'available')
        self.queue(self.tip)
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'blocked')
        self.assertIn('Source-SHA256', self.worker.diagnostic)
        self.assertEqual(self.applied, [])
        self.assertIsNone(self.worker.attempt())
        self.assertFalse((self.path / 'request.json').exists())

    def test_lighttpd_release_offer_verifies_approval_without_touching_native_software(self):
        from types import SimpleNamespace
        approval = self.git('rev-parse', 'urf-update-1')
        offers = []
        self.worker = self.au.Worker(self.state, self.source, self,
                                     lighttpd=SimpleNamespace(ready=lambda candidate: offers.append(candidate.sha)))
        self.assertEqual(self.worker.bootstrap_lighttpd(self.base, self.pin, offer_only=True),
                         {'candidate': self.tip, 'approval': approval})
        self.assertEqual(offers, [self.tip])
        self.assertIsNone(self.worker.policy())
        self.assertFalse((self.path / 'bootstrap.json').exists())
        with self.assertRaises(self.au.Blocked):
            self.worker.bootstrap_lighttpd(self.base, self.pin, self.tip, approval, offer_only=True)

    def test_lighttpd_bootstrap_rejects_wrong_approval_and_enrolls_exact_install(self):
        import types
        calls = []
        approval = self.git('rev-parse', 'urf-update-1')
        def bootstrap(tree, worker_fd, candidate, *, backup_ready):
            calls.append((candidate.sha, candidate.approval))
            self.assertEqual((tree / 'update.sh').read_text(), 'approved')
            with self.assertRaises(self.au.Busy):
                self.worker.poll(apply=True)
            backup_ready('approved-update-lighttpd-backup-abcdefgh', 'd' * 64)
            return self.next_receipt

        layout = types.SimpleNamespace(bootstrap=bootstrap, ready=lambda candidate: None,
                                       receipt_for_revision=lambda rev, **kw: self.next_receipt)
        self.worker = self.au.Worker(self.state, self.source, self, lighttpd=layout)
        args = (self.base, self.pin, self.tip)
        with self.assertRaisesRegex(self.au.Blocked, 'changed'):
            self.worker.bootstrap_lighttpd(*args, 'f' * 40)
        self.assertEqual(calls, [])
        self.assertIsNone(self.worker.policy())
        result = self.worker.bootstrap_lighttpd(*args, approval)
        self.assertEqual(result['installed'], self.tip)
        self.assertEqual(self.worker.policy()['layout'], 'lighttpd-legacy')
        self.assertEqual(self.worker.policy()['mode'], 'manual')
        self.assertEqual(self.worker.policy()['receipt'], self.next_receipt)
        self.assertEqual(calls, [(self.tip, approval)])
        self.assertIsNone(self.state.read('bootstrap.json')[0])
        with self.assertRaisesRegex(self.au.Blocked, 'layout'):
            self.worker.configure(self.tip, self.pin, 'manual')

    def test_lighttpd_release_offer_also_verifies_the_signed_source_inventory(self):
        from types import SimpleNamespace
        self.git('tag', '-s', '-f', '-m', 'Source-SHA256: ' + '0' * 64, 'urf-update-1')
        self.worker = self.au.Worker(self.state, self.source, self, lighttpd=SimpleNamespace())
        with self.assertRaisesRegex(self.au.Blocked, 'Source-SHA256'):
            self.worker.bootstrap_lighttpd(self.base, self.pin, offer_only=True)
        self.assertIsNone(self.worker.policy())
        self.assertFalse((self.path / 'bootstrap.json').exists())

    def test_lighttpd_release_offer_refuses_incompatible_signed_candidate_before_migration(self):
        import approved_update_lighttpd as lighttpd

        self.worker = self.au.Worker(self.state, self.source, self, lighttpd=self.au.Native(lighttpd))
        with self.assertRaisesRegex(self.au.Blocked, 'unsupported Lighttpd layout'):
            self.worker.bootstrap_lighttpd(self.base, self.pin, offer_only=True)
        self.assertIsNone(self.worker.policy())

    def test_inconclusive_lighttpd_bootstrap_blocks_configure_and_retry(self):
        import types
        attempts = []
        def bootstrap(*args, backup_ready):
            attempts.append(True)
            backup_ready('approved-update-lighttpd-backup-abcdefgh', 'd' * 64)
            raise RuntimeError('simulated uncertain native state')
        layout = types.SimpleNamespace(bootstrap=bootstrap, ready=lambda candidate: None)
        self.worker = self.au.Worker(self.state, self.source, self, lighttpd=layout)
        args = (self.base, self.pin, self.tip, self.git('rev-parse', 'urf-update-1'))
        with self.assertRaisesRegex(self.au.Blocked, 'inspect'):
            self.worker.bootstrap_lighttpd(*args)
        self.assertIsNone(self.worker.policy())
        self.assertEqual(self.state.read('bootstrap.json')[0]['candidate'], self.tip)
        with self.assertRaisesRegex(self.au.Blocked, 'inspect'):
            self.worker.bootstrap_lighttpd(*args)
        with self.assertRaisesRegex(self.au.Blocked, 'inspect'):
            self.configure()
        self.assertEqual(attempts, [True])

    def test_verified_numeric_floor_survives_disable_and_reenrollment(self):
        self.configure()
        self.approve('urf-update-010', 'new approval', self.base)
        self.assertEqual(self.worker.poll(apply=False)['phase'], 'idle')
        self.worker.disable()
        self.configure()
        self.git('tag', '-d', 'urf-update-010')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'blocked')
        self.assertIn('regress', self.worker.diagnostic)

    def test_verified_approval_same_number_cannot_be_replaced(self):
        self.configure()
        self.assertEqual(self.worker.poll(apply=False)['phase'], 'available')
        self.git('tag', '-d', 'urf-update-1')
        self.approve('urf-update-01', 'different tag object, same commit')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'blocked')
        self.assertIn('changed', self.worker.diagnostic)

    def test_higher_verified_number_is_remembered_even_if_native_gate_refuses(self):
        self.configure()
        self.approve('urf-update-2', 'higher')
        self.ready_error = self.au.Blocked('draft present')
        self.assertEqual(self.worker.poll(apply=False)['phase'], 'blocked')
        self.git('tag', '-d', 'urf-update-2')
        self.ready_error = None
        self.assertEqual(self.worker.poll(apply=False)['phase'], 'blocked')
        self.assertIn('regress', self.worker.diagnostic)

    def test_manual_requires_exact_request_from_available_status(self):
        self.configure()
        self.queue(self.tip)
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'available')
        self.assertFalse((self.path / 'request.json').exists())
        self.assertEqual(self.applied, [])
        self.queue(self.tip)
        self.assertEqual(self.worker.poll(apply=False)['phase'], 'available')
        self.assertEqual(self.applied, [])
        self.assertEqual(self.worker.poll(apply=True), {'format': 1, 'mode': 'manual',
                         'phase': 'updated', 'installed': self.tip, 'candidate': self.tip,
                         'approval': self.git('rev-parse', 'refs/tags/urf-update-1'),
                         'checked_at': self.now})
        self.assertEqual(self.applied, ['approved'])
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'idle')
        self.assertEqual(self.applied, ['approved'])

    def test_manual_request_for_superseded_candidate_is_discarded(self):
        self.configure()
        self.worker.poll(apply=False)
        self.queue(self.tip)
        next_tip = self.commit('new approval')
        self.approve('urf-update-2', 'new approval')
        self.assertEqual(self.worker.poll(apply=True)['candidate'], next_tip)
        self.assertEqual(self.applied, [])
        self.assertFalse((self.path / 'request.json').exists())

    def test_manual_request_expires_and_cannot_be_revived_by_check(self):
        self.configure()
        self.worker.poll(apply=False)
        self.queue(self.tip)
        self.now += self.au.REQUEST_TTL
        self.worker.poll(apply=False)
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'available')
        self.assertEqual(self.applied, [])

    def test_manual_request_gets_full_lifetime_from_queue_without_renewing_offer(self):
        self.configure()
        status = self.worker.poll(apply=False)
        self.now += self.au.REQUEST_TTL - 1
        self.queue(self.tip)
        self.now += self.au.REQUEST_TTL - 1
        self.assertEqual(self.worker.poll(apply=False)['checked_at'], status['checked_at'])
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'updated')

    def test_request_queued_after_offer_expiry_is_not_renewed(self):
        self.configure()
        self.worker.poll(apply=False)
        self.now += self.au.REQUEST_TTL + 1
        self.queue(self.tip)
        self.worker.poll(apply=False)
        self.assertFalse((self.path / 'request.json').exists())
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'available')
        self.assertEqual(self.applied, [])

    def test_new_signed_tag_for_same_commit_requires_a_new_confirmation(self):
        self.configure()
        offered = self.worker.poll(apply=False)
        self.assertEqual(offered.get('approval'), self.git('rev-parse', 'refs/tags/urf-update-1'))
        label = self.worker.state.read('offer-tag.json')[0]
        self.assertEqual(label, dict(format=1, tag='urf-update-1', candidate=self.tip,
                                    approval=offered['approval'], checked_at=offered['checked_at']))
        self.assertNotIn('tag', offered)
        self.queue(self.tip)
        self.approve('urf-update-2', 'new approval, same commit')
        offered = self.worker.poll(apply=True)
        self.assertEqual(offered['phase'], 'available')
        self.assertEqual(offered['approval'], self.git('rev-parse', 'refs/tags/urf-update-2'))
        self.assertEqual(self.worker.state.read('offer-tag.json')[0],
                         dict(label, tag='urf-update-2', approval=offered['approval'],
                              checked_at=offered['checked_at']))
        self.assertFalse((self.path / 'request.json').exists())
        self.assertEqual(self.applied, [])

    def test_wrong_tag_oid_in_request_is_not_accepted_for_exact_commit(self):
        self.configure()
        self.worker.poll(apply=False)
        self.queue(self.tip, approval=self.base)
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'available')
        self.assertFalse((self.path / 'request.json').exists())
        self.assertEqual(self.applied, [])

    def test_manual_request_has_no_extra_fields(self):
        self.configure()
        self.worker.poll(apply=False)
        self.queue(self.tip, confirmation=True)
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'available')
        self.assertEqual(self.applied, [])

    def test_automatic_check_cannot_apply_and_native_block_does_not_attempt(self):
        self.configure('automatic')
        self.assertEqual(self.worker.poll(apply=False)['phase'], 'available')
        self.ready_error = self.au.Blocked('private path')
        status = self.worker.poll(apply=True)
        self.assertEqual(status['phase'], 'blocked')
        self.assertNotIn('private path', str(status))
        self.assertFalse((self.path / 'attempt.json').exists())
        self.assertEqual(self.applied, [])
        self.ready_error = None
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'updated')

    def test_caught_failure_requires_reconciliation_and_never_retries(self):
        self.configure('automatic')
        self.apply_error = RuntimeError('private output')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'failed')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'failed')
        self.worker.reconcile(self.base)
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'blocked')
        self.assertEqual(self.applied, ['approved'])
        self.apply_error = None
        self.commit('different candidate')
        self.approve('urf-update-2', 'approved')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'updated')

    def test_recovery_refuses_to_relabel_old_software_as_candidate(self):
        self.configure('automatic')
        self.apply_error = RuntimeError('synthetic rollback after a health refusal')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'failed')
        with self.assertRaisesRegex(self.au.Blocked, 'receipt'):
            self.worker.reconcile(self.tip)
        self.assertEqual(self.worker.policy()['installed'], self.base)
        self.assertIsNotNone(self.worker.attempt())

    def test_precheckpoint_interruption_can_reconcile_only_the_exact_prior_receipt(self):
        self.configure('automatic')
        with patch.object(self, 'apply', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.worker.poll(apply=True)
        attempt = self.worker.attempt()
        assert attempt is not None
        self.assertIsNone(attempt['checkpoint'])
        with patch.object(self, 'inspect_update_recovery', return_value=self.receipt_digest) as inspect:
            with self.assertRaisesRegex(self.au.Blocked, 'receipt'):
                self.worker.reconcile(self.tip)
            inspect.assert_not_called()
            self.worker.reconcile(self.base)
            inspect.assert_called_once_with(self.base, attempt['prior_receipt'], None, None, None)
        self.assertIsNone(self.worker.attempt())
        self.assertEqual(self.worker.policy()['installed'], self.base)

    def test_receipt_differing_from_prepared_checkpoint_keeps_attempt_unresolved(self):
        self.configure('automatic')
        def mismatched_output(*args, on_prepared):
            on_prepared('maintenance-backup-abcdefgh', 'c' * 64, 'd' * 64)
            return 'e' * 64
        with patch.object(self, 'apply', side_effect=mismatched_output):
            self.assertEqual(self.worker.poll(apply=True)['phase'], 'failed')
        attempt = self.worker.attempt()
        assert attempt is not None
        self.assertEqual(attempt['checkpoint']['intended_receipt'], 'd' * 64)
        self.assertEqual(self.worker.policy()['installed'], self.base)

    def test_late_prewrite_refusal_requires_fresh_verification_and_confirmation(self):
        self.configure()
        self.worker.poll(apply=False)
        self.queue(self.tip)
        self.apply_error = self.au.LateNativeBlock('draft arrived while compiling')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'blocked')
        self.assertFalse((self.path / 'attempt.json').exists())
        self.assertFalse((self.path / 'request.json').exists())
        self.apply_error = None
        self.receipt_available = True
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'available')
        self.assertEqual(self.applied, ['approved'])
        self.queue(self.tip)
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'updated')
        self.assertEqual(self.applied, ['approved', 'approved'])

    def test_enrolling_can_provision_missing_native_transaction_lock(self):
        self.receipt_available = False
        self.configure()
        self.assertEqual(self.state.read('policy.json')[0]['receipt'], self.receipt_digest)

    def test_missing_success_receipt_leaves_failure_journal(self):
        self.configure('automatic')
        self.next_receipt = None
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'failed')
        self.assertTrue((self.path / 'attempt.json').exists())

    def test_receipt_drift_after_enrolling_blocks_before_apply(self):
        self.configure('automatic')
        self.receipt_digest = '3' * 64
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'blocked')
        self.assertFalse((self.path / 'attempt.json').exists())
        self.assertEqual(self.applied, [])

    def test_native_result_receipt_becomes_next_policy_pin(self):
        self.configure('automatic')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'updated')
        self.assertEqual(self.state.read('policy.json')[0].get('receipt'), self.next_receipt)

    def test_interruption_blocks_all_candidates_until_operator_inspection(self):
        self.configure('automatic')
        self.apply_error = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.worker.poll(apply=True)
        self.commit('different candidate')
        self.approve('urf-update-2', 'approved')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'blocked')
        self.assertEqual(self.worker.poll(apply=True)['phase'], 'blocked')
        self.assertEqual(self.applied, ['approved'])
        self.receipt_digest = self.next_receipt  # Simulate a verified candidate after an interruption.
        self.worker.reconcile(self.tip)
        self.assertEqual(json.loads((self.path / 'policy.json').read_text())['installed'], self.tip)

    def test_state_files_must_be_root_private_regular_and_single_link(self):
        self.configure()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
        for name in ('policy.json', 'status.json', 'request.lock', 'worker.lock'):
            self.assertEqual((self.path / name).stat().st_mode & 0o777, 0o600)
        self.worker.poll(apply=False)
        self.queue(self.tip)
        os.link(self.path / 'request.json', self.root / 'second-link')
        with self.assertRaisesRegex(self.au.Blocked, 'Unsafe update state'):
            self.worker.poll(apply=True)
        self.assertEqual(self.applied, [])

    def test_inconsistent_policy_and_status_is_closed_even_in_automatic_mode(self):
        self.configure('automatic')
        with self.state.lock('request.lock'):
            status, _ = self.state.read('status.json')
            status['mode'] = 'manual'  # E.g., death during a mode change.
            self.state.write('status.json', status)
        with self.assertRaisesRegex(self.au.Blocked, 'policy and status disagree'):
            self.worker.poll(apply=True)
        self.assertEqual(self.applied, [])

    def test_disable_removes_policy_and_queue_without_applying(self):
        self.configure()
        self.worker.poll(apply=False)
        self.queue(self.tip)
        self.worker.disable()
        self.assertIsNone(self.worker.poll(apply=True))
        self.assertEqual(self.applied, [])
        self.assertFalse((self.path / 'policy.json').exists())
        self.assertFalse((self.path / 'request.json').exists())


class NativeAdapterTests(unittest.TestCase):
    def test_calls_only_trusted_transaction_and_preserves_refusal_types(self):
        import approved_updates as au

        class Transaction:
            class Refused(RuntimeError):
                pass

            error: RuntimeError | None = None
            calls = []

            def receipt(self, *, create_lock):
                self.calls.append(('receipt', create_lock))
                if self.error:
                    raise self.error
                return '1' * 64

            def check_candidate(self, candidate):
                self.calls.append(('ready', candidate))

            def apply(self, *args, on_prepared):
                self.calls.append(('apply', *args))
                if self.error:
                    raise self.error
                on_prepared('maintenance-backup-abcdefgh', 'c' * 64, '2' * 64)
                return '2' * 64

        tx = Transaction()
        native = au.Native(tx)
        self.assertEqual(native.receipt(create_lock=True), '1' * 64)
        native.ready('verified-candidate')
        args = (Path('/verified/checkout'), 1, 'verified-candidate', '1' * 64)
        checkpoint = []
        def prepared(*evidence):
            checkpoint.extend(evidence)
        self.assertEqual(native.apply(*args, on_prepared=prepared), '2' * 64)
        self.assertEqual(checkpoint, ['maintenance-backup-abcdefgh', 'c' * 64, '2' * 64])
        self.assertEqual(tx.calls, [('receipt', True), ('ready', 'verified-candidate'), ('apply', *args)])
        tx.error = tx.Refused('native state changed')
        with self.assertRaisesRegex(au.Blocked, 'native state changed'):
            native.receipt()
        with self.assertRaisesRegex(au.LateNativeBlock, 'native state changed'):
            native.apply(*args, on_prepared=prepared)
        tx.error = RuntimeError('uncertain outcome')
        with self.assertRaisesRegex(RuntimeError, 'uncertain outcome'):
            native.apply(*args, on_prepared=prepared)


class UnitTests(unittest.TestCase):
    def test_optional_units_load_in_systemd_client(self):
        units = ROOT / 'installer/systemd'
        service = units / 'urf-approved-update.service'
        timer = units / 'urf-approved-update.timer'
        self.assertIn('approved_updates.py run', service.read_text())
        self.assertNotIn('[Install]', service.read_text())
        self.assertIn('WantedBy=timers.target', timer.read_text())
        result = subprocess.run(['/usr/bin/systemd-analyze', 'verify', '--man=no', service, timer],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
