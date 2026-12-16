#!/usr/bin/python3
"""Opt-in, SSH-signed software updates for native URFD-NG Enhanced installs."""

import argparse
import base64
import binascii
from collections import deque
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
from selectors import DefaultSelector, EVENT_READ
import signal
import stat
import subprocess
import sys
import tempfile
import time

REPOSITORY = 'https://github.com/jlthenetworker/urfd-ng-enhanced.git'
GIT = '/usr/bin/git'
SSH_KEYGEN = '/usr/bin/ssh-keygen'
CURL = '/usr/bin/curl'
BWRAP = '/usr/bin/bwrap'
SYSTEMD_RUN = '/usr/bin/systemd-run'
PRLIMIT = '/usr/bin/prlimit'
SHA = re.compile(rb'[0-9a-f]{40}')
TAG = re.compile(rb'refs/tags/urf-update-[0-9]+(?:\^\{\})?')
KEY_TYPES = {b'ssh-ed25519', b'ssh-rsa', b'ecdsa-sha2-nistp256',
             b'ecdsa-sha2-nistp384', b'ecdsa-sha2-nistp521'}
MAX_TREE_FILES = 10000
MAX_TREE_BYTES = 64 * 1024 * 1024
MAX_ADVERTISEMENT_BYTES = 1024 * 1024
MAX_PACK_BYTES = 64 * 1024 * 1024
MAX_TAG_BYTES = 64 * 1024
MAX_COMMIT_BYTES = 1024 * 1024
MAX_ANCESTRY_COMMITS = 10000
MAX_GRAPH_BYTES = 32 * 1024 * 1024
MAX_GIT_SECONDS = 180
MAX_HTTP_SECONDS = 70
MAX_HTTP_RATE = 4 * 1024 * 1024
STATE_DIR = Path('/var/lib/urf-config-supervisor/approved-update')
REQUEST_TTL = 900
SECOND_NS = 1_000_000_000
MODES = ('manual', 'automatic')
MANAGED = 'managed-nginx'
LIGHTTPD = 'lighttpd-legacy'
BOOTSTRAP_ANCHOR = '2f4c542e72962ac4183b3dd3ec63b04376f4b12c'
PHASES = ('idle', 'available', 'applying', 'updated', 'blocked', 'failed')


class Blocked(RuntimeError):
    """An update was refused before the software transaction."""


class Busy(Blocked):
    """Another update worker has the worker lock."""


class LateNativeBlock(Blocked):
    """The trusted native transaction positively confirmed refusal before any writes."""


def clean_env(home, tmp=None):
    return {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C',
            'HOME': str(home), 'TMPDIR': str(tmp or home)}


def key_pin(value):
    lines = value.strip().splitlines()
    if len(lines) != 1 or any(c < 32 and c != 9 for c in lines[0]):
        raise Blocked('Expected one plain SSH public key')
    fields = lines[0].split()
    if len(fields) < 2 or fields[0] not in KEY_TYPES:
        raise Blocked('Expected one plain SSH public key')
    try:
        decoded = base64.b64decode(fields[1], validate=True)
    except (ValueError, binascii.Error):
        raise Blocked('Invalid SSH public key') from None
    if not decoded.startswith(len(fields[0]).to_bytes(4, 'big') + fields[0]):
        raise Blocked('Invalid SSH public key type')
    return b' '.join(fields[:2]).decode('ascii')


def public_key(path, *, expected_fingerprint=None):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as key_file:
        info = os.fstat(key_file.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 8192:
            raise Blocked('Invalid SSH public key file')
        raw = key_file.read(8193)
        if len(raw) > 8192:
            raise Blocked('Invalid SSH public key file')
        pin = key_pin(raw)
    result = subprocess.run([SSH_KEYGEN, '-l', '-E', 'sha256', '-f', '/dev/stdin'],
                            input=pin.encode('ascii') + b'\n', env=clean_env('/'),
                            capture_output=True, timeout=10)
    if result.returncode:
        raise Blocked('Invalid SSH public key')
    if expected_fingerprint is not None:
        columns = result.stdout.split()
        if (not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}', expected_fingerprint) or len(columns) < 2
                or columns[1] != expected_fingerprint.encode('ascii')):
            raise Blocked('Publisher public key does not match the expected SHA256 fingerprint')
    return pin


def valid_sha(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}', value) is not None


def valid_receipt(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def tag_order(ref):
    return decimal_order(ref.rsplit(b'-', 1)[1].lstrip(b'0') or b'0')


def decimal_order(digits):
    return len(digits), digits  # Compare as decimals without conversion to integers.


def bounded_output(argv, *, cwd, env, label, limit, deadline, data=None, refused=None, identity=None):
    """Never buffer arbitrary child output or pass its diagnostics to the operator."""
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise Blocked(f'{label} exceeded its time budget')
        return seconds

    output = bytearray()
    try:
        # An anonymous bounded input avoids pipe write/read deadlocks and a second
        # disk copy of a pack. Child stdout is drained to a strict size limit.
        request = (os.fdopen(os.memfd_create('urf-approved-input'), 'w+b')
                   if data is not None else nullcontext())
        with request as stream, DefaultSelector() as selector:
            if stream is not None and data is not None:
                stream.write(data)
                stream.seek(0)
            remaining()
            credentials = {} if identity is None else dict(user=identity[0], group=identity[1], extra_groups=[])
            with subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True,
                                  stdin=stream if stream is not None else subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **credentials) as child:
                try:
                    stdout = child.stdout
                    assert stdout is not None  # Requested subprocess.PIPE above.
                    selector.register(stdout, EVENT_READ)
                    while selector.select(timeout=remaining()):
                        chunk = os.read(stdout.fileno(), min(65536, limit + 1 - len(output)))
                        if not chunk:
                            break
                        output.extend(chunk)
                        if len(output) > limit:
                            raise Blocked(f'{label} exceeded its output budget')
                    else:
                        raise Blocked(f'{label} exceeded its time budget')
                    if child.wait(timeout=remaining()):
                        raise Blocked(refused or f'{label} rejected the update or exceeded its budget')
                finally:
                    if child.returncode is None:
                        try:
                            os.killpg(child.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
    except (OSError, subprocess.TimeoutExpired):
        raise Blocked(f'{label} is unavailable or exceeded its time budget') from None
    return output


def advertised_refs(reply):
    """Decode only the bounded smart-HTTP v0 advertisement; no Git network parser."""
    def packets():
        position = 0
        while position < len(reply):
            token = reply[position:position + 4]
            if not re.fullmatch(rb'[0-9a-fA-F]{4}', token):
                raise Blocked('Invalid update tag advertisement packet')
            size = int(token, 16)
            if size == 0:
                position += 4
                yield b''
                continue
            if not 4 < size <= 65520 or position + size > len(reply):
                raise Blocked('Invalid update tag advertisement packet length')
            yield bytes(reply[position + 4:position + size])
            position += size

    stream = packets()
    if next(stream, None) != b'# service=git-upload-pack\n' or next(stream, None) != b'':
        raise Blocked('Expected a smart HTTPS v0 update tag advertisement')
    for index, line in enumerate(stream):
        if not line:
            if next(stream, None) is None:
                return
            break
        if index == 0:
            line = line.partition(b'\0')[0]
        oid, sep, ref = line.rstrip(b'\n').partition(b' ')
        if not sep or not SHA.fullmatch(oid):
            raise Blocked('Invalid update tag advertisement ref')
        yield oid + b'\t' + ref
    raise Blocked('Incomplete or trailing update tag advertisement')


# Only cURL handles untrusted TLS/HTTP and it runs as a transient systemd
# DynamicUser, not the root worker or the reflector UID. The service receives
# no writable persistent paths or request state, and exits independently on
# timeout, even if the root controller is interrupted. Only a bounded response
# crosses its stdout pipe; offline Git gets no permitted transport.
HTTP_SANDBOX = (
    'DynamicUser=yes', 'ProtectSystem=strict', 'ProtectHome=yes',
    'PrivateDevices=yes', 'InaccessiblePaths=/tmp /var/tmp -/dev/shm',
    'ProtectKernelTunables=yes', 'ProtectKernelModules=yes', 'ProtectControlGroups=yes',
    'NoNewPrivileges=yes', 'CapabilityBoundingSet=', 'RestrictSUIDSGID=yes',
    'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6', 'KillMode=control-group',
    'TasksMax=16', 'MemoryMax=64M', 'LimitFSIZE=0', 'UMask=0077',
    'TimeoutStartSec=10s', 'TimeoutStopSec=2s', f'RuntimeMaxSec={MAX_HTTP_SECONDS + 2}s',
)


def http_download(url, protocol, work, deadline, *, label, limit, data=None):
    args = [CURL, '--disable', '--fail', '--silent', '--proto', '=' + protocol,
            '--proxy', '', '--noproxy', '*', '--connect-timeout', '10', '--max-time', str(MAX_HTTP_SECONDS),
            '--limit-rate', str(MAX_HTTP_RATE), '--max-filesize', str(limit),
            '--header', 'Git-Protocol: version=0', '--header', 'Cache-Control: no-cache']
    if data is not None:
        args.extend(['--header', 'Content-Type: application/x-git-upload-pack-request',
                     '--header', 'Accept: application/x-git-upload-pack-result', '--data-binary', '@-'])
    args.extend(['--url', url])
    if protocol == 'https':
        if not Path('/run/systemd/system').is_dir():
            raise Blocked('The HTTPS update channel requires the systemd system service manager')
        properties = ['--property=' + value for value in HTTP_SANDBOX]
        args = [SYSTEMD_RUN, '--no-ask-password', '--quiet', '--pipe', '--wait', '--collect',
                '--service-type=exec', '--expand-environment=no', *properties, '--',
                '/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', 'HOME=/', 'LC_ALL=C', *args]
    return bounded_output(args, cwd=work, env=clean_env('/'), label=label, limit=limit,
                          deadline=min(deadline, time.monotonic() + MAX_HTTP_SECONDS + 15), data=data,
                          refused=f'{label} exceeded its budget or the isolated download failed')


class GitSource:
    def __init__(self, url=REPOSITORY, *, protocol='https', git_identity=None):
        # Local repository injection is for tests only; the CLI accepts no overrides.
        self.url = url
        self.protocol = protocol
        self.git_identity = git_identity

    def highest_approval(self, incoming):
        if self.protocol == 'file':  # Non-CLI scratch repository injection only.
            advertised = incoming.git('ls-remote', '--tags', '--', self.url, 'refs/tags/urf-update-*',
                                      limit=MAX_ADVERTISEMENT_BYTES).splitlines()
        elif self.protocol in ('https', 'http'):  # HTTP is for loopback test fixtures only.
            response = http_download(self.url + '/info/refs?service=git-upload-pack', self.protocol,
                                     incoming.work, incoming.deadline, label='Update tag advertisement',
                                     limit=MAX_ADVERTISEMENT_BYTES)
            advertised = advertised_refs(response)
        else:
            raise Blocked('Unsupported update transport')
        refs = {}
        for line in advertised:
            oid, sep, ref = line.partition(b'\t')
            match = TAG.fullmatch(ref)
            if match:
                if not sep or not SHA.fullmatch(oid) or ref in refs or len(ref) > 1024:
                    raise Blocked('Invalid update tag advertisement')
                refs[ref] = oid
        annotated = [ref[:-3] for ref in refs if ref.endswith(b'^{}')]
        if not annotated:
            return None
        ref = max(annotated, key=tag_order)
        if sum(tag_order(name) == tag_order(ref) for name in annotated) != 1:
            raise Blocked('Ambiguous highest numeric update tag')
        if ref not in refs:
            raise Blocked('Incomplete annotated tag advertisement')
        return ref, refs[ref], refs[ref + b'^{}']

    def discover(self, work, installed, pin, *, verified=lambda number, oid: None):
        if not valid_sha(installed):
            raise Blocked('Invalid installed commit')
        if self.protocol != 'file':
            return self.discover_http(work, installed, pin, verified)
        incoming = GitRepository(work, 'file')
        selected = self.highest_approval(incoming)
        if not selected:
            return None
        ref, advertised_oid, target = selected
        incoming.git('init', '--bare', '--template=', '--object-format=sha1', str(incoming.repo))
        incoming.git('fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head',
                     '--no-auto-maintenance', '--', self.url,
                     ref.decode('ascii') + ':refs/approved/tag', in_repo=True)
        oid = incoming.git('rev-parse', '--verify', 'refs/approved/tag^{tag}', in_repo=True).strip()
        if oid != advertised_oid:
            raise Blocked('Update tag changed during fetch')
        _, _, source_sha256 = signed_tag(
            incoming.git('cat-file', 'tag', oid.decode('ascii'), in_repo=True, limit=MAX_TAG_BYTES), ref, target)
        incoming.signer.write_bytes(allowed_signer(pin))
        incoming.git('verify-tag', '--', oid.decode('ascii'), in_repo=True)
        sha = target.decode('ascii')
        if incoming.git('cat-file', '-t', sha, in_repo=True).strip() != b'commit':
            raise Blocked('Update tag does not point directly to a commit')
        verified(tag_order(ref)[1].decode('ascii'), oid.decode('ascii'))
        if sha == installed:
            return None
        incoming.git('merge-base', '--is-ancestor', installed, sha, in_repo=True)
        return Candidate(incoming, sha, incoming.tree(sha), oid.decode('ascii'), source_sha256,
                         ref.rsplit(b'/', 1)[1].decode('ascii'))

    def discover_http(self, work, installed, pin, verified):
        incoming = OfflineGitRepository(work, self.git_identity)
        selected = self.highest_approval(incoming)
        if not selected:
            return None
        ref, oid, target = selected
        # No haves, thin pack, sideband, or redirects. Git never handles HTTP.
        request = b'0032want ' + oid + b'\n00000009done\n'
        reply = http_download(self.url + '/git-upload-pack', self.protocol, work, incoming.deadline,
                              label='Update pack', limit=MAX_PACK_BYTES + 8, data=request)
        if not reply.startswith(b'0008NAK\nPACK'):
            raise Blocked('Expected a standalone smart HTTPS update pack')
        if self.highest_approval(incoming) != selected:
            raise Blocked('Update tag changed during fetch')
        incoming.pack = bytes(memoryview(reply)[8:])
        del reply
        with incoming.objects() as objects:
            payload, signature, source_sha256 = signed_tag(
                git_object(objects, 'tag', oid, MAX_TAG_BYTES), ref, target)
            incoming.verify(payload, signature, allowed_signer(pin))
            commit = git_object(objects, 'commit', target, MAX_COMMIT_BYTES)
            tree, parents = commit_links(commit)
            verified(tag_order(ref)[1].decode('ascii'), oid.decode('ascii'))
            if target == installed.encode('ascii'):
                return None
            require_ancestor(objects, target, parents, installed.encode('ascii'))
            entries = offline_tree(objects, tree)
        return Candidate(incoming, target.decode('ascii'), entries, oid.decode('ascii'), source_sha256,
                         ref.rsplit(b'/', 1)[1].decode('ascii'))


def signed_tag(raw, ref, target):
    header, sep, message = raw.partition(b'\n\n')
    lines = header.split(b'\n')
    ssh_begin = b'-----BEGIN SSH SIGNATURE-----\n'
    if (not sep or len(lines) != 4 or lines[:3] !=
            [b'object ' + target, b'type commit', b'tag ' + ref.rsplit(b'/', 1)[1]]
            or not lines[3].startswith(b'tagger ')
            or (b'\n' + message).count(b'\n' + ssh_begin) != 1
            or not message.endswith(b'\n-----END SSH SIGNATURE-----\n')):
        raise Blocked('Expected a direct SSH-signed update tag with its advertised name')
    offset = raw.rindex(b'\n' + ssh_begin) + 1
    signed_message = raw[len(header) + len(sep):offset]
    first, lf, notes = signed_message.partition(b'\n')
    field = re.fullmatch(rb'Source-SHA256: ([0-9a-f]{64})', first)
    if (not field or not lf or b'\r' in signed_message or b'\0' in signed_message
            or (notes and not notes.startswith(b'\n'))
            or any(line.lstrip().lower().startswith(b'source-sha256') for line in notes.split(b'\n'))):
        raise Blocked('Expected one canonical Source-SHA256 field in the signed update tag')
    return raw[:offset], raw[offset:], field[1].decode('ascii')


def allowed_signer(pin):
    return ('urfd-approved-update namespaces="git" ' + key_pin(pin.encode('ascii')) + '\n').encode('ascii')


def git_object(reader, kind, oid, budget):
    """Check Git object IDs; the publisher's SHA-256 independently binds build inputs."""
    reader.request(oid)
    fields = reader.header().split(b' ')
    encoded = kind.encode('ascii')
    if (len(fields) != 3 or fields[:2] != [oid, encoded]
            or not re.fullmatch(rb'0|[1-9][0-9]{0,9}', fields[2])):
        raise Blocked(f'Missing or invalid offline Git {kind} object')
    size = int(fields[2])
    if size > budget:
        raise Blocked(f'Offline Git {kind} object exceeded its budget')
    data = reader.read(size)
    try:
        digest = hashlib.sha1(encoded + b' ' + fields[2] + b'\0')
    except ValueError:
        raise Blocked('SHA-1 Git object verification is unavailable on this host') from None
    digest.update(data)
    if reader.read(1) != b'\n' or digest.hexdigest().encode('ascii') != oid:
        raise Blocked(f'Offline Git {kind} object does not match its expected ID')
    return data


def commit_links(raw):
    header, sep, _ = raw.partition(b'\n\n')
    if not sep or not header.startswith(b'tree ') or not SHA.fullmatch(header[5:45]) or header[45:46] != b'\n':
        raise Blocked('Invalid offline Git commit header')
    parents = []
    offset = 46
    while header.startswith(b'parent ', offset):
        oid = header[offset + 7:offset + 47]
        if not SHA.fullmatch(oid) or header[offset + 47:offset + 48] != b'\n':
            raise Blocked('Invalid offline Git commit parent')
        if len(parents) >= MAX_ANCESTRY_COMMITS:
            raise Blocked('Offline Git commit has too many parents')
        parents.append(oid)
        offset += 48
    return header[5:45], parents


def require_ancestor(objects, target, parents, installed):
    pending = deque(parents)
    queued = {target, *parents}
    if len(queued) > MAX_ANCESTRY_COMMITS:
        raise Blocked('Offline Git ancestry exceeded its object budget')
    budget = MAX_GRAPH_BYTES
    while pending:
        if installed in queued:
            commit_links(git_object(objects, 'commit', installed, min(MAX_COMMIT_BYTES, budget)))
            return
        oid = pending.popleft()
        raw = git_object(objects, 'commit', oid, min(MAX_COMMIT_BYTES, budget))
        budget -= len(raw)
        _, links = commit_links(raw)
        for parent in links:
            if parent not in queued:
                queued.add(parent)
                if len(queued) > MAX_ANCESTRY_COMMITS:
                    raise Blocked('Offline Git ancestry exceeded its object budget')
                pending.append(parent)
    raise Blocked('Update is not a strict descendant of the installed commit')


def offline_tree(objects, tree):
    return source_tree(tree, lambda oid, budget: git_object(objects, 'tree', oid, budget))


def source_tree(tree, read_tree):
    result = {}
    nodes = 0
    budget = MAX_GRAPH_BYTES

    def walk(oid, prefix, depth):
        nonlocal nodes, budget
        raw = read_tree(oid, budget)
        budget -= len(raw)
        offset = 0
        names = set()
        while offset < len(raw):
            end = raw.find(b'\0', offset, offset + 264)
            if end < 0 or end + 21 > len(raw):
                raise Blocked('Invalid offline Git tree entry')
            mode, _, name = raw[offset:end].partition(b' ')
            item = raw[end + 1:end + 21].hex().encode('ascii')
            offset = end + 21
            nodes += 1
            if nodes > 2 * MAX_TREE_FILES:
                raise Blocked('Offline Git tree exceeded its entry budget')
            path = prefix + name
            if (mode not in (b'40000', b'100644', b'100755') or not name or name in names
                    or name.lower() in (b'.', b'..', b'.git') or depth > 32
                    or len(name) > 255 or len(path) > 1024 or b'/' in name or b'\\' in name
                    or any(c < 32 or c == 127 for c in name)):
                raise Blocked('Unsafe update tree path, link, or unsupported entry')
            names.add(name)
            try:
                decoded = path.decode('utf-8')
            except UnicodeError:
                raise Blocked('Unsupported update tree path encoding') from None
            if mode == b'40000':
                walk(item, path + b'/', depth + 1)
            else:
                result[decoded] = (mode == b'100755', item)
                if len(result) > MAX_TREE_FILES:
                    raise Blocked('Update tree has too many files')

    walk(tree, b'', 1)
    return result


class OfflineGitRepository:
    def __init__(self, work, identity):
        self.work = work
        self.identity = identity
        self.deadline = time.monotonic() + MAX_GIT_SECONDS
        self.pack = b''

    @contextmanager
    def objects(self):
        # Bootstrap must install and validate this helper alongside the worker.
        # Lazy import after the CLI has selected its protected module directory.
        import approved_update_git as sandbox
        try:
            with sandbox.objects(BWRAP, self.identity, self.deadline, self.pack, MAX_PACK_BYTES) as reader:
                yield reader
        except sandbox.Refused as exc:
            raise Blocked(str(exc)) from None

    def verify(self, payload, signature, signers):
        import approved_update_git as sandbox
        try:
            if not sandbox.verify(BWRAP, self.identity, self.deadline, payload, signature, signers):
                raise Blocked('Update tag signature did not match the pinned SSH key or its sandbox failed')
        except sandbox.Refused as exc:
            raise Blocked(str(exc)) from None

    def blobs(self, entries):
        # A later approved extraction may run after discovery. Reopen only the
        # original immutable pack in a fresh box, never its writable Git state.
        budget = MAX_TREE_BYTES
        with self.objects() as objects:
            for _, oid in entries.values():
                content = git_object(objects, 'blob', oid, budget)
                budget -= len(content)
                yield content


class GitRepository:
    """Host Git for scratch file:// fixtures and the offline publisher tool."""

    def __init__(self, work, protocol, *, reviewed_repo=None, reviewed_identity=None):
        if protocol != 'file':
            raise Blocked('Host Git is only permitted for explicit local repositories')
        self.work = work
        self.deadline = time.monotonic() + MAX_GIT_SECONDS
        self.repo = work / 'objects.git'
        self.reviewed_repo = reviewed_repo
        if reviewed_identity is not None and (reviewed_repo is None or min(reviewed_identity) <= 0):
            raise ValueError('Reviewed Git subprocess requires a non-root identity and a local repository.')
        self.reviewed_identity = reviewed_identity
        self.signer = work / 'allowed-signers'
        home = work / 'git-home'
        home.mkdir(mode=0o700)
        self.env = clean_env(home, work)
        self.env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_SYSTEM='/dev/null',
                        GIT_CONFIG_GLOBAL='/dev/null', GIT_ATTR_NOSYSTEM='1',
                        GIT_NO_REPLACE_OBJECTS='1', GIT_TERMINAL_PROMPT='0',
                        GIT_CEILING_DIRECTORIES=str(work.parent), GIT_ALLOW_PROTOCOL=protocol)
        if reviewed_repo is not None:
            self.env.update(GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1', GIT_OPTIONAL_LOCKS='0')
        self.options = ['-c', 'core.hooksPath=/dev/null', '-c', 'core.attributesFile=/dev/null',
                        '-c', 'fetch.fsckObjects=true', '-c', 'gc.auto=0',
                        '-c', 'core.packedGitLimit=32m', '-c', 'core.packedGitWindowSize=4m',
                        '-c', 'credential.helper=', '-c', 'gpg.format=ssh',
                        '-c', f'gpg.ssh.program={SSH_KEYGEN}',
                        '-c', f'gpg.ssh.allowedSignersFile={self.signer}']

    def git(self, *args, in_repo=False, data=None, limit=65536):
        directory = [f'--git-dir={self.repo}'] if in_repo else []
        if self.reviewed_repo is not None:
            directory = ['-C', str(self.reviewed_repo)]
        argv = [PRLIMIT, f'--fsize={MAX_PACK_BYTES}', '--as=536870912', '--cpu=60',
                '--core=0', '--nofile=64', '--', GIT, *self.options, *directory, *args]
        reason = {'verify-tag': 'Update tag signature did not match the pinned SSH key',
                  'merge-base': 'Update is not a strict descendant of the installed commit'}
        return bytes(bounded_output(argv, cwd='/' if self.reviewed_identity else self.work,
                                    env=self.env, label=f'Git {args[0]}',
                                    limit=limit, deadline=self.deadline, data=data,
                                    refused=reason.get(args[0]), identity=self.reviewed_identity))

    def tree(self, sha):
        result = {}
        for record in self.git('ls-tree', '-rz', '--full-tree', sha, in_repo=True,
                               limit=MAX_TREE_FILES * 1100).split(b'\0'):
            if not record:
                continue
            meta, sep, raw = record.partition(b'\t')
            parts = meta.split(b' ')
            try:
                path = raw.decode('utf-8')
            except UnicodeError:
                raise Blocked('Unsupported update tree path encoding') from None
            if (not sep or len(parts) != 3 or parts[0] not in (b'100644', b'100755')
                    or parts[1] != b'blob' or not SHA.fullmatch(parts[2])
                    or len(raw) > 1024 or len(raw.split(b'/')) > 32 or b'\\' in raw
                    or any(c < 32 or c == 127 for c in raw)
                    or any(p.lower() in ('', '.', '..', '.git') or len(p.encode()) > 255
                           for p in path.split('/')) or path in result):
                raise Blocked('Unsafe update tree path, link, or unsupported entry')
            result[path] = (parts[0] == b'100755', parts[2])
            if len(result) > MAX_TREE_FILES:
                raise Blocked('Update tree has too many files')
        if any(str(parent) in result for name in result for parent in PurePosixPath(name).parents):
            raise Blocked('Conflicting update tree paths')
        return result


    def blobs(self, entries):
        oids = [oid for _, oid in entries.values()]
        query = b''.join(oid + b'\n' for oid in oids)
        sizes = []
        for line in self.git('cat-file', '--batch-check', in_repo=True, data=query,
                             limit=MAX_TREE_FILES * 80).splitlines():
            fields = line.split()
            if (len(fields) != 3 or fields[1] != b'blob' or not fields[2].isdigit()
                    or len(fields[2]) > 10):
                raise Blocked('Invalid update tree blob')
            sizes.append((fields[0], int(fields[2])))
        if [oid for oid, _ in sizes] != oids or sum(n for _, n in sizes) > MAX_TREE_BYTES:
            raise Blocked('Invalid or oversized update tree')
        objects = io.BytesIO(self.git('cat-file', '--batch', in_repo=True, data=query,
                                     limit=MAX_TREE_BYTES + MAX_TREE_FILES * 80))
        for oid, size in sizes:
            if objects.readline(128) != oid + b' blob ' + str(size).encode('ascii') + b'\n':
                raise Blocked('Update tree blob changed')
            content = objects.read(size)
            if len(content) != size or objects.read(1) != b'\n':
                raise Blocked('Incomplete update tree blob')
            yield content
        if objects.read(1):
            raise Blocked('Unexpected extra update data')


def inventory_sha256(repo, entries, *, materialize=None):
    """v1: domain + u32 count + (u32 path size, UTF-8 path, Git mode,
    u64 blob size, raw blob) in ascending bytewise path order. Integers are
    unsigned big-endian and Git modes are exactly six ASCII bytes.
    """
    ordered = dict(sorted(entries.items(), key=lambda entry: entry[0].encode('utf-8')))
    digest = hashlib.sha256(b'urfd-ng-approved-source-v1\0' + len(ordered).to_bytes(4, 'big'))
    with closing(repo.blobs(ordered)) as blobs:
        for (name, (executable, _)), content in zip(ordered.items(), blobs, strict=True):
            path = name.encode('utf-8')
            digest.update(len(path).to_bytes(4, 'big'))
            digest.update(path)
            digest.update(b'100755' if executable else b'100644')
            digest.update(len(content).to_bytes(8, 'big'))
            digest.update(content)
            if materialize is not None:
                materialize(path, executable, content)
    return digest.hexdigest()


@dataclass
class Candidate:
    repo: GitRepository | OfflineGitRepository
    sha: str
    entries: dict
    approval: str
    source_sha256: str
    tag: str

    def extract(self):
        # Hash exactly what the trusted worker writes, not an inventory from
        # Git. The sandbox cannot access this private tree. No build gets it
        # until the SHA-256 matches the publisher's signed tag message.
        def materialize(path, executable, content):
            # Do not transcode the exact signed path bytes through the locale.
            dest = os.path.join(os.fsencode(tree), path)
            os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as output:
                output.write(content)
                os.fchmod(output.fileno(), 0o700 if executable else 0o600)

        with tempfile.TemporaryDirectory(prefix='source-', dir=self.repo.work) as staging:
            tree = Path(staging) / 'checkout'
            tree.mkdir(mode=0o700)
            if inventory_sha256(self.repo, self.entries, materialize=materialize) != self.source_sha256:
                raise Blocked('Signed Source-SHA256 does not match the reconstructed update source')
            return tree.rename(self.repo.work / 'checkout')


def unique_json(data):
    def object_from_pairs(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise ValueError('Duplicate JSON member')
            result[name] = value
        return result

    def invalid_number(constant):
        raise ValueError('Nonfinite JSON number')

    return json.loads(data.decode('utf-8'), object_pairs_hook=object_from_pairs,
                      parse_constant=invalid_number)


def record_shape(value, keys):
    return (isinstance(value, dict) and value.keys() == keys
            and type(value['format']) is int and value['format'] == 1)


def trusted_parents(path):
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise Blocked('Unsafe parent directory for native update')


def private_file(fd, owner, mode=0o600):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != mode):
        raise Blocked('Unsafe update state or native file')
    return info


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class State:
    """Root-private files. All protocol changes require the request lock."""

    def __init__(self, path=STATE_DIR, *, owner=0, verify_ancestors=True):
        self.path = path
        self.owner = owner
        self.verify_ancestors = verify_ancestors

    def open(self, *, create=False):
        if self.verify_ancestors:
            try:
                trusted_parents(self.path)
                if stat.S_IMODE(self.path.parent.lstat().st_mode) != 0o700:
                    raise Blocked('Native supervisor state directory must be private')
            except FileNotFoundError:
                if not create:
                    return False
                raise Blocked('Native supervisor state directory does not exist') from None
        if create:
            try:
                self.path.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                sync_directory(self.path.parent)
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return False
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != self.owner
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise Blocked('Unsafe update state directory')
        return True

    @contextmanager
    def lock(self, name, *, nonblocking=False, create=True):
        access = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
        fd = os.open(self.path / name, access | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
        try:
            private_file(fd, self.owner)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
            except BlockingIOError:
                raise Busy('Another update operation holds the lock') from None
            # The in-process transaction does not pass the worker lock to the
            # build or checker. Close the descriptor to release the lock.
            yield fd
        finally:
            os.close(fd)

    def read(self, name, *, tolerate_invalid=False):
        try:
            fd = os.open(self.path / name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None, None
        except OSError:
            raise Blocked('Unsafe update state file') from None
        with os.fdopen(fd, 'rb') as stream:
            info = private_file(stream.fileno(), self.owner)
            try:
                data = stream.read(16385)
                if len(data) > 16384:
                    raise ValueError('State is too large')
                return unique_json(data), info.st_mtime_ns
            except (ValueError, RecursionError):
                if tolerate_invalid:
                    return None, info.st_mtime_ns
                raise Blocked('Invalid update state record') from None

    def write(self, name, value):
        fd, tmp = tempfile.mkstemp(prefix='.state-', dir=self.path)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write((json.dumps(value, sort_keys=True) + '\n').encode('ascii'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path / name)
            sync_directory(self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def remove(self, name):
        try:
            (self.path / name).unlink()
        except FileNotFoundError:
            return
        sync_directory(self.path)


class Worker:
    def __init__(self, state, source, native, *, lighttpd=None, clock=time.time):
        self.state = state
        self.source = source
        self.native = native
        self.lighttpd = lighttpd
        self.clock = clock
        self.diagnostic = None

    def adapter(self, layout):
        if layout == MANAGED:
            return self.native
        if layout == LIGHTTPD and self.lighttpd is not None:
            return self.lighttpd
        raise Blocked('Approved update layout is not supported on this host')

    def require_no_bootstrap(self):
        if self.state.read('bootstrap.json')[1] is not None:
            raise Blocked('Unresolved Lighttpd bootstrap; inspect the host before any update')
        if self.state.read('fresh-enrollment.json')[1] is not None:
            raise Blocked('Incomplete fresh updater enrollment; use setup.sh --resume-approved-update')

    def enrollment_status(self):
        """Read local records only; no network, receipt lock creation or status publication."""
        if not self.state.open():
            return {'policy': 'absent', 'status': 'absent', 'fresh_recovery_record': False}
        with ExitStack() as locks:
            missing_lock = False
            for name in ('worker.lock', 'request.lock'):
                try:
                    locks.enter_context(self.state.lock(name, nonblocking=True, create=False))
                except FileNotFoundError:
                    missing_lock = True
            policy = self.policy()
            status = self.previous_status()
            fresh = self.fresh_enrollment_record()
            if missing_lock and (policy or status or fresh):
                raise Blocked('Enrollment records exist but a state lock is missing; inspect the host or retry if setup is running')
            result = {'policy': 'absent' if policy is None else 'present',
                      'status': 'absent' if status is None else 'present',
                      'fresh_recovery_record': fresh is not None}
            if policy:
                result.update(installed=policy['installed'], mode=policy['mode'], layout=policy['layout'])
            if status:
                result['status_matches_policy'] = bool(policy and all(
                    policy[key] == status[key] for key in ('installed', 'mode')))
            if fresh:
                result['fresh_revision'] = fresh['installed']
            return result

    def fresh_enrollment_record(self):
        record, stamp = self.state.read('fresh-enrollment.json')
        if stamp is None:
            return None
        if (not isinstance(record, dict) or record.keys() != {'format', 'installed', 'receipt', 'signing_key'}
                or type(record['format']) is not int or record['format'] != 2
                or not valid_sha(record['installed']) or not valid_receipt(record['receipt'])
                or not isinstance(record['signing_key'], str) or not record['signing_key'].isascii()
                or key_pin(record['signing_key'].encode('ascii')) != record['signing_key']):
            raise Blocked('Invalid fresh enrollment record; operator inspection required')
        return record

    def finish_fresh_enrollment(self, installed, signing_key, provision, *, receipt=None, resume=False):
        """Finish only this fresh installation's provisioning and manual enrollment."""
        if not valid_sha(installed) or key_pin(signing_key.encode('ascii')) != signing_key:
            raise Blocked('Invalid fresh enrollment revision or publisher key')
        if (resume and receipt is not None) or (not resume and not valid_receipt(receipt)):
            raise Blocked('Fresh enrollment requires the receipt produced by this wizard run')
        if not self.state.open(create=not resume):
            raise Blocked('No fresh updater enrollment to resume')
        with self.state.lock('worker.lock', nonblocking=True, create=not resume), \
                self.state.lock('request.lock', nonblocking=True, create=not resume):
            recorded = self.fresh_enrollment_record()
            if (resume != (recorded is not None) or self.state.read('bootstrap.json')[1] is not None
                    or self.attempt() or self.approval_floor() or self.state.read('request.json')[1] is not None):
                raise Blocked('No matching fresh enrollment to continue, or other update state needs inspection')
            policy = self.policy()
            status = self.previous_status()
            if not resume and (policy or status):
                raise Blocked('Existing updater policy or status; refusing fresh enrollment')
            # Resume can only use provenance durably captured from a successful
            # exact comparison with the wizard's in-memory receipt.
            receipt = recorded['receipt'] if recorded else receipt
            record = {'format': 2, 'installed': installed, 'receipt': receipt, 'signing_key': signing_key}
            expected = {**record, 'format': 1, 'layout': MANAGED, 'mode': 'manual'}
            if ((recorded and recorded != record) or (policy is not None and policy != expected)
                    or (policy and not status)
                    or (status and (status['installed'], status['mode'], status['phase'], status['candidate'],
                                    status['approval']) != (installed, 'manual', 'idle', '', ''))):
                raise Blocked('Fresh enrollment revision, publisher, or state differs; refusing to overwrite it')
            with self.native.fresh_enrollment_lock() as verify:
                verify(receipt)
                if not resume:
                    self.state.write('fresh-enrollment.json', record)
                provision()
                verify(receipt)
                if status is None:
                    self.publish(expected, 'idle')
                if policy is None:
                    self.state.write('policy.json', expected)
                if self.policy() != expected:
                    raise Blocked('Could not verify fresh enrollment policy')
                self.require_consistent_status(expected, self.previous_status())
                self.state.remove('fresh-enrollment.json')

    @staticmethod
    def valid_bootstrap_backup(name, digest):
        return (isinstance(name, str) and
                re.fullmatch(r'approved-update-lighttpd-backup-[a-z0-9_]{8}', name) is not None and
                valid_receipt(digest))

    def bootstrap_attempt(self):
        attempt, stamp = self.state.read('bootstrap.json')
        if stamp is None:
            raise Blocked('No Lighttpd bootstrap attempt to recover')
        fields = {'format', 'candidate', 'approval', 'signing_key', 'backup', 'backup_digest'}
        if (not record_shape(attempt, fields) or not valid_sha(attempt['candidate']) or
                not valid_sha(attempt['approval']) or not isinstance(attempt['signing_key'], str) or
                not attempt['signing_key'].isascii() or
                key_pin(attempt['signing_key'].encode('ascii')) != attempt['signing_key'] or
                not ((attempt['backup'] is None and attempt['backup_digest'] is None) or
                     self.valid_bootstrap_backup(attempt['backup'], attempt['backup_digest']))):
            raise Blocked('Invalid Lighttpd bootstrap journal; inspect the host')
        return attempt

    def approval_floor(self):
        value, stamp = self.state.read('approval-floor.json')
        if stamp is not None and (not record_shape(value, {'format', 'number', 'approval'})
                                  or not isinstance(value['number'], str)
                                  or not re.fullmatch(r'0|[1-9][0-9]*', value['number'])
                                  or not valid_sha(value['approval'])):
            raise Blocked('Invalid approval floor; operator inspection required')
        return value

    def policy(self):
        value, stamp = self.state.read('policy.json')
        if stamp is None:
            return None
        if (not record_shape(value, {'format', 'installed', 'mode', 'signing_key', 'receipt', 'layout'})
                or value['layout'] not in (MANAGED, LIGHTTPD)
                or value['mode'] not in MODES or not valid_sha(value['installed'])
                or not valid_receipt(value['receipt'])
                or not isinstance(value['signing_key'], str)
                or not value['signing_key'].isascii()
                or key_pin(value['signing_key'].encode('ascii')) != value['signing_key']):
            raise Blocked('Invalid update policy')
        return value

    def valid_update_checkpoint(self, layout, checkpoint, prior_receipt):
        if (not isinstance(checkpoint, dict) or set(checkpoint) != {'backup', 'backup_digest', 'intended_receipt'}
                or not valid_receipt(checkpoint['intended_receipt'])
                or checkpoint['intended_receipt'] == prior_receipt):
            return False
        name, digest = checkpoint['backup'], checkpoint['backup_digest']
        if layout == LIGHTTPD:
            return self.valid_bootstrap_backup(name, digest)
        return (isinstance(name, str) and re.fullmatch(r'maintenance-backup-[a-z0-9_]{8}', name) is not None
                and valid_receipt(digest))

    def attempt(self):
        value, stamp = self.state.read('attempt.json')
        if stamp is not None and (not record_shape(value, {'format', 'installed', 'candidate', 'approval', 'phase',
                                                            'layout', 'prior_receipt', 'checkpoint'})
                                  or not valid_sha(value['installed']) or not valid_sha(value['candidate'])
                                  or not valid_sha(value['approval'])
                                  or value['installed'] == value['candidate']
                                  or value['phase'] not in ('applying', 'failed')
                                  or value['layout'] not in (MANAGED, LIGHTTPD)
                                  or not valid_receipt(value['prior_receipt'])
                                  or (value['checkpoint'] is not None and not self.valid_update_checkpoint(
                                      value['layout'], value['checkpoint'], value['prior_receipt']))):
            raise Blocked('Invalid update attempt journal; operator inspection required')
        return value

    def previous_status(self):
        value, stamp = self.state.read('status.json')
        if stamp is not None and (not record_shape(value, {'format', 'mode', 'phase', 'installed',
                                                            'candidate', 'approval', 'checked_at'})
                                  or value['mode'] not in MODES or value['phase'] not in PHASES
                                  or not valid_sha(value['installed'])
                                  or not ((value['candidate'] == value['approval'] == '')
                                          or (valid_sha(value['candidate']) and valid_sha(value['approval'])))
                                  or (value['phase'] == 'available' and not value['candidate'])
                                  or type(value['checked_at']) is not int or value['checked_at'] < 0):
            raise Blocked('Invalid published update status')
        return value

    @staticmethod
    def require_consistent_status(policy, status):
        if not status or any(status[key] != policy[key] for key in ('mode', 'installed')):
            raise Blocked('Enrolled policy and status disagree; operator inspection required')
        if status['phase'] in ('applying', 'failed'):
            raise Blocked('Missing update attempt journal; operator inspection required')

    def publish(self, policy, phase, candidate='', approval='', *, checked_at=None):
        status = {'format': 1, 'mode': policy['mode'], 'phase': phase,
                  'installed': policy['installed'], 'candidate': candidate, 'approval': approval,
                  'checked_at': int(self.clock()) if checked_at is None else checked_at}
        self.state.write('status.json', status)
        return status

    def publish_offer(self, policy, candidate, *, checked_at=None):
        status = self.publish(policy, 'available', candidate.sha, candidate.approval, checked_at=checked_at)
        # Preserve format-1 status for older readers; this label is optional.
        label = {key: status[key] for key in ('format', 'candidate', 'approval', 'checked_at')}
        try:
            self.state.write('offer-tag.json', dict(label, tag=candidate.tag))
        except (OSError, Blocked):
            pass  # Presentation metadata must not affect queueing or applying.
        return status

    def discard_request(self):
        self.state.read('request.json', tolerate_invalid=True)
        self.state.remove('request.json')

    def publish_without_request(self, policy, phase, candidate='', approval=''):
        with self.state.lock('request.lock'):
            self.discard_request()
            return self.publish(policy, phase, candidate, approval)

    def verified_receipt(self, expected=None, *, create_lock=False, layout=MANAGED, revision=None):
        native = self.adapter(layout)
        if layout == LIGHTTPD:
            receipt = native.receipt_for_revision(revision, create_lock=create_lock)
        else:
            receipt = native.receipt(create_lock=True) if create_lock else native.receipt()
        if not valid_receipt(receipt) or (expected is not None and receipt != expected):
            raise Blocked('Native software receipt differs from the enrolled installation')
        return receipt

    def configure(self, installed, signing_key, mode, *, layout=MANAGED):
        if mode not in MODES or not valid_sha(installed):
            raise Blocked('Expected a full lowercase installed commit and supported mode')
        if not signing_key.isascii() or key_pin(signing_key.encode('ascii')) != signing_key:
            raise Blocked('Invalid pinned SSH key')
        self.state.open(create=True)
        with self.state.lock('worker.lock', nonblocking=True), self.state.lock('request.lock'):
            self.require_no_bootstrap()
            policy = self.policy()
            self.approval_floor()
            self.previous_status()
            if self.attempt():
                raise Blocked('Unresolved update attempt; operator inspection required')
            if policy and policy['installed'] != installed:
                raise Blocked('Enrolled revision differs; inspect before disabling and enrolling again')
            if policy and policy['layout'] != layout:
                raise Blocked('Refusing to change the enrolled update layout')
            receipt = self.verified_receipt(policy['receipt'] if policy else None, create_lock=not policy,
                                            layout=layout, revision=installed)
            self.discard_request()
            policy = {'format': 1, 'mode': mode, 'installed': installed, 'signing_key': signing_key,
                      'receipt': receipt, 'layout': layout}
            self.publish(policy, 'idle')
            self.state.write('policy.json', policy)

    def check_approval_floor(self, floor, number, approval):
        if floor and decimal_order(number) < decimal_order(floor['number']):
            raise Blocked('Signed update approval regressed below the verified floor')
        if floor and number == floor['number']:
            if approval != floor['approval']:
                raise Blocked('Signed update approval changed at the verified number')
            return
        self.state.write('approval-floor.json', {'format': 1, 'number': number, 'approval': approval})

    def bootstrap_lighttpd(self, anchor, signing_key, revision=None, approval=None, *, offer_only=False):
        """Offer or perform a first signed install; never label old bytes as a commit."""
        native = self.adapter(LIGHTTPD)
        preview = revision is None and approval is None
        if offer_only and not preview:
            raise Blocked('Release-offer verification never installs software')
        if not preview and not (valid_sha(revision) and valid_sha(approval)):
            raise Blocked('An exact revision and signed approval are required')
        self.state.open(create=True)
        with self.state.lock('worker.lock', nonblocking=True) as worker_fd:
            with self.state.lock('request.lock'):
                self.require_no_bootstrap()
                if self.policy() is not None or self.attempt() is not None or self.previous_status() is not None:
                    raise Blocked('Lighttpd bootstrap requires an unenrolled host with no pending maintenance')
                if self.state.read('request.json', tolerate_invalid=True)[1] is not None:
                    raise Blocked('Unexpected update queue; inspect before bootstrap')
            floor = self.approval_floor()
            with tempfile.TemporaryDirectory(prefix='verified-bootstrap-', dir=self.state.path) as tmp:
                def remember(number, oid):
                    self.check_approval_floor(floor, number, oid)
                candidate = self.source.discover(Path(tmp), anchor, signing_key, verified=remember)
                if candidate is None:
                    raise Blocked('No verified forward approval is available for Lighttpd bootstrap')
                if self.state.read(f'retired-{candidate.sha}.json')[1] is not None:
                    raise Blocked('Previously attempted commit will not be retried')
                # The bundle verifies the signed tree before preparing a
                # legacy monitor. Candidate compatibility is required on every
                # route; the install then independently verifies the host.
                if offer_only:
                    candidate.extract()
                native.ready(candidate)
                if preview:
                    return {'candidate': candidate.sha, 'approval': candidate.approval}
                if (candidate.sha, candidate.approval) != (revision, approval):
                    raise Blocked('The approved revision or tag changed; check the current approval')
                revision, approval = candidate.sha, candidate.approval
                verified_at = self.clock()
                tree = candidate.extract()
                if not 0 <= self.clock() - verified_at < REQUEST_TTL:
                    raise Blocked('Verified bootstrap candidate expired before maintenance')
                attempt = {'format': 1, 'candidate': revision, 'approval': approval,
                           'signing_key': signing_key, 'backup': None, 'backup_digest': None}
                self.state.write('bootstrap.json', attempt)

                def backup_ready(name, digest):
                    if attempt['backup'] is not None or not self.valid_bootstrap_backup(name, digest):
                        raise Blocked('Invalid durable Lighttpd backup evidence')
                    attempt.update(backup=name, backup_digest=digest)
                    self.state.write('bootstrap.json', attempt)

                try:
                    receipt = native.bootstrap(tree, worker_fd, candidate, backup_ready=backup_ready)
                    if attempt['backup'] is None or not valid_receipt(receipt):
                        raise Blocked('Missing trusted bootstrap receipt')
                    self.verified_receipt(receipt, layout=LIGHTTPD, revision=revision)
                except LateNativeBlock:
                    if attempt['backup'] is None:
                        self.state.remove('bootstrap.json')
                    raise
                except Exception:
                    raise Blocked('Lighttpd bootstrap did not complete; inspect the host before retrying') from None
            with self.state.lock('request.lock'):
                policy = {'format': 1, 'mode': 'manual', 'installed': revision, 'signing_key': signing_key,
                          'receipt': receipt, 'layout': LIGHTTPD}
                result = self.publish(policy, 'updated', revision, approval)
                self.state.write('policy.json', policy)
                self.state.remove('bootstrap.json')
                return result

    def recover_lighttpd(self, revision, approval, outcome):
        """Record a verified interrupted first install or verified old baseline."""
        native = self.adapter(LIGHTTPD)
        if outcome not in ('restored', 'installed') or not self.state.open():
            raise Blocked('An exact recorded Lighttpd attempt and inspected result are required')
        with self.state.lock('worker.lock', nonblocking=True), self.state.lock('request.lock'):
            attempt = self.bootstrap_attempt()
            if (revision, approval) != (attempt['candidate'], attempt['approval']):
                raise Blocked('Lighttpd recovery must match the exact attempted revision and approval')
            floor = self.approval_floor()
            if not floor or floor['approval'] != approval or self.attempt() is not None:
                raise Blocked('Lighttpd bootstrap journal disagrees with update state; inspect the host')
            policy = self.policy()
            status = self.previous_status()
            new_policy = {'format': 1, 'mode': 'manual', 'installed': revision,
                          'signing_key': attempt['signing_key'], 'layout': LIGHTTPD}
            if policy and any(policy[k] != v for k, v in new_policy.items()):
                raise Blocked('Lighttpd bootstrap journal disagrees with enrolled policy')
            if status and (status['mode'], status['phase'], status['installed'], status['candidate'],
                           status['approval']) != ('manual', 'updated', revision, revision, approval):
                raise Blocked('Lighttpd bootstrap journal disagrees with published status')
            result = native.inspect_bootstrap_recovery(revision, attempt['backup'], attempt['backup_digest'])
            if outcome == 'installed':
                if (attempt['backup'] is None or not valid_receipt(result) or
                        (policy and policy['receipt'] != result)):
                    raise Blocked('Lighttpd installed result was not verified; the bootstrap journal was retained')
            elif result != 'restored':
                raise Blocked('Lighttpd restored baseline was not verified; the bootstrap journal was retained')

            # Persist replay refusal first. Retrying this recovery is safe if
            # power fails during the following policy/status writes.
            retired = f'retired-{revision}.json'
            record, stamp = self.state.read(retired)
            retired_record = {'format': 1, 'candidate': revision, 'approval': approval,
                              'outcome': outcome, 'kind': 'lighttpd-bootstrap'}
            if stamp is not None and record != retired_record:
                raise Blocked('Conflicting Lighttpd recovery record; inspect the host')
            if stamp is None:
                self.state.write(retired, retired_record)
            self.discard_request()
            if outcome == 'installed':
                new_policy['receipt'] = result
                self.publish(new_policy, 'updated', revision, approval)
                self.state.write('policy.json', new_policy)
            else:
                self.state.remove('policy.json')
                self.state.remove('status.json')
            self.state.remove('bootstrap.json')
            return outcome

    def disable(self):
        if not self.state.open():
            return
        with self.state.lock('worker.lock', nonblocking=True), self.state.lock('request.lock'):
            self.require_no_bootstrap()
            self.policy()
            self.previous_status()
            if self.attempt():
                raise Blocked('Stop the timer and inspect the unresolved update before disabling')
            self.state.read('request.json', tolerate_invalid=True)
            self.state.remove('policy.json')
            self.state.remove('status.json')
            self.state.remove('request.json')

    def reconcile(self, installed):
        """Record an operator-inspected result, never repeat the attempted commit."""
        if not self.state.open():
            raise Blocked('No update attempt to reconcile')
        with self.state.lock('worker.lock', nonblocking=True), self.state.lock('request.lock'):
            self.require_no_bootstrap()
            policy = self.policy()
            attempt = self.attempt()
            self.previous_status()
            if (not policy or not attempt or installed not in (attempt['installed'], attempt['candidate'])
                    or policy['installed'] not in (attempt['installed'], attempt['candidate'])
                    or policy['layout'] != attempt['layout']):
                raise Blocked('Inspected revision must match the prior or attempted commit')
            checkpoint = attempt['checkpoint'] or {}
            old_receipt, new_receipt = attempt['prior_receipt'], checkpoint.get('intended_receipt')
            receipts = {attempt['installed']: old_receipt, attempt['candidate']: new_receipt}
            if receipts[installed] is None or policy['receipt'] != receipts[policy['installed']]:
                raise Blocked('No matching durable receipt for the inspected revision and enrolled policy')
            native = self.adapter(policy['layout'])
            receipt = native.inspect_update_recovery(installed, old_receipt, new_receipt,
                                                     checkpoint.get('backup'), checkpoint.get('backup_digest'))
            if receipt != receipts[installed]:
                raise Blocked('Verified installed receipt does not match the inspected revision')
            self.discard_request()
            # Retain this refusal even across disable/re-enrollment. Write it before
            # clearing the attempt, including when an operator accepts the new revision.
            retired = f"retired-{attempt['candidate']}.json"
            record, stamp = self.state.read(retired)
            if stamp is not None and record != attempt:
                raise Blocked('Conflicting retired update attempt; inspect the host')
            if stamp is None:
                self.state.write(retired, attempt)
            policy['installed'] = installed
            policy['receipt'] = receipt
            self.state.write('policy.json', policy)
            self.publish(policy, 'idle')
            self.state.remove('attempt.json')

    def approved(self, policy, sha, approval):
        """Check/consume only under the short request flock, not the worker flock alone."""
        previous = self.previous_status()
        self.require_consistent_status(policy, previous)
        request, queued_at = self.state.read('request.json', tolerate_invalid=True)
        now = int(self.clock() * SECOND_NS)
        if policy['mode'] == 'automatic' or queued_at is None:
            return policy['mode'] == 'automatic', None
        if (previous['phase'] == 'available' and previous['candidate'] == sha
                and previous['approval'] == approval
                and 0 <= queued_at - previous['checked_at'] * SECOND_NS < REQUEST_TTL * SECOND_NS
                and 0 <= now - queued_at < REQUEST_TTL * SECOND_NS
                and record_shape(request, {'format', 'candidate', 'approval'})
                and request['candidate'] == sha and request['approval'] == approval):
            return True, previous['checked_at']
        self.state.remove('request.json')
        return False, None

    def poll(self, *, apply):
        self.diagnostic = None
        if not self.state.open():
            return None
        with self.state.lock('worker.lock', nonblocking=True) as worker_fd:
            with self.state.lock('request.lock'):
                self.require_no_bootstrap()
                policy = self.policy()
                if not policy:
                    return None
                attempt = self.attempt()
                status = self.previous_status()
                if attempt:
                    self.discard_request()
                    self.diagnostic = 'An unresolved maintenance attempt requires operator inspection.'
                    phase = 'failed' if attempt['phase'] == 'failed' else 'blocked'
                    return self.publish(policy, phase, attempt['candidate'], attempt['approval'])
                self.require_consistent_status(policy, status)
            with tempfile.TemporaryDirectory(prefix='verified-', dir=self.state.path) as temp:
                return self.poll_candidate(policy, Path(temp), worker_fd, apply)

    def poll_candidate(self, policy, work, worker_fd, apply):
        sha = ''
        approval = ''
        floor = self.approval_floor()
        seen = False

        def remember(number, approval):
            nonlocal seen
            self.check_approval_floor(floor, number, approval)
            seen = True

        layout = policy['layout']
        native = self.adapter(layout)
        try:
            candidate = self.source.discover(work, policy['installed'], policy['signing_key'],
                                             verified=remember)
            if not candidate:
                if floor and not seen:
                    raise Blocked('Signed update approval regressed: verified tag no longer advertised')
                return self.publish_without_request(policy, 'idle')
            sha = candidate.sha
            approval = candidate.approval
            verified_at = int(self.clock())
            _, retired = self.state.read(f'retired-{sha}.json')
            if retired is not None:
                raise Blocked('Previously attempted commit will not be retried')
            native.ready(candidate)
            self.verified_receipt(policy['receipt'], layout=layout, revision=policy['installed'])
        except Blocked as exc:
            self.diagnostic = str(exc)
            return self.publish_without_request(policy, 'blocked', sha, approval)

        with self.state.lock('request.lock'):
            approved, original_check = self.approved(policy, sha, approval)
            if not apply or not approved:
                return self.publish_offer(policy, candidate, checked_at=original_check)
        try:
            tree = candidate.extract()
            native.ready(candidate)
            self.verified_receipt(policy['receipt'], layout=layout, revision=policy['installed'])
        except Blocked as exc:
            self.diagnostic = str(exc)
            return self.publish_without_request(policy, 'blocked', sha, approval)

        with self.state.lock('request.lock'):
            if not 0 <= int(self.clock()) - verified_at <= REQUEST_TTL:
                self.diagnostic = 'Verified candidate expired before maintenance could start.'
                self.discard_request()
                return self.publish(policy, 'blocked', sha, approval)
            approved, _ = self.approved(policy, sha, approval)
            if not approved:
                return self.publish_offer(policy, candidate)
            attempt = {'format': 1, 'installed': policy['installed'], 'candidate': sha,
                       'approval': approval, 'phase': 'applying', 'layout': layout,
                       'prior_receipt': policy['receipt'], 'checkpoint': None}
            self.discard_request()
            self.state.write('attempt.json', attempt)
            self.publish(policy, 'applying', sha, approval)
        def prepared(name, digest, intended_receipt):
            checkpoint = {'backup': name, 'backup_digest': digest, 'intended_receipt': intended_receipt}
            if valid_receipt(intended_receipt) and intended_receipt == attempt['prior_receipt']:
                raise LateNativeBlock('Candidate would not change the enrolled native receipt')
            if attempt['checkpoint'] is not None or not self.valid_update_checkpoint(
                    layout, checkpoint, attempt['prior_receipt']):
                raise Blocked('Invalid durable native update checkpoint')
            # The worker flock alone protects this private journal. The native
            # adapter cannot mutate the installation before this write returns.
            attempt['checkpoint'] = checkpoint
            self.state.write('attempt.json', attempt)

        try:
            receipt = native.apply(tree, worker_fd, candidate, policy['receipt'], on_prepared=prepared)
            if not attempt['checkpoint'] or receipt != attempt['checkpoint']['intended_receipt']:
                raise RuntimeError('Verified native transaction did not match its durable receipt checkpoint')
        except Exception as exc:
            with self.state.lock('request.lock'):
                # Only a typed pre-write result from the trusted local adapter can
                # clear the journal. Re-reading via the still-blocked native gate
                # is neither necessary nor reliable; the next poll rechecks it.
                if isinstance(exc, LateNativeBlock) and attempt['checkpoint'] is None:
                    self.diagnostic = 'Native maintenance refused before writes; a fresh approval check is required.'
                    status = self.publish(policy, 'blocked', sha, approval)
                    self.state.remove('attempt.json')
                    return status
                attempt['phase'] = 'failed'
                self.diagnostic = 'Maintenance did not complete; inspect the native installation before reconciling.'
                self.state.write('attempt.json', attempt)
                return self.publish(policy, attempt['phase'], sha, approval)
        with self.state.lock('request.lock'):
            policy['installed'] = sha
            policy['receipt'] = receipt
            self.state.write('policy.json', policy)
            status = self.publish(policy, 'updated', sha, approval)
            self.state.remove('attempt.json')
            return status


class Native:
    """Translate typed results from the trusted, preinstalled transaction."""
    def __init__(self, transaction):
        self.transaction = transaction

    def ready(self, candidate):
        try:
            self.transaction.check_candidate(candidate)
        except self.transaction.Refused as exc:
            raise Blocked(str(exc)) from None

    def receipt(self, *, create_lock=False):
        try:
            return self.transaction.receipt(create_lock=create_lock)
        except self.transaction.Refused as exc:
            raise Blocked(str(exc)) from None

    @contextmanager
    def fresh_enrollment_lock(self):
        with ExitStack() as stack:
            try:
                verify = stack.enter_context(self.transaction.fresh_enrollment_lock())
            except self.transaction.Refused as exc:
                raise Blocked(str(exc)) from None

            def checked(expected):
                try:
                    verify(expected)
                except self.transaction.Refused as exc:
                    raise Blocked(str(exc)) from None

            yield checked

    def receipt_for_revision(self, revision, *, create_lock=False):
        try:
            return self.transaction.receipt_for_revision(revision, create_lock=create_lock)
        except self.transaction.Refused as exc:
            raise Blocked(str(exc)) from None

    def bootstrap(self, tree, worker_fd, candidate, *, backup_ready):
        try:
            return self.transaction.bootstrap(tree, worker_fd, candidate, confirm='INSTALL VERIFIED LIGHTTPD',
                                              backup_ready=backup_ready)
        except self.transaction.Refused as exc:
            raise LateNativeBlock(str(exc)) from None

    def inspect_bootstrap_recovery(self, revision, backup, digest):
        try:
            return self.transaction.inspect_bootstrap_recovery(revision, backup, digest)
        except self.transaction.Refused as exc:
            raise Blocked(str(exc)) from None

    def inspect_update_recovery(self, revision, prior_receipt, intended_receipt, backup, digest):
        try:
            return self.transaction.inspect_update_recovery(revision, prior_receipt, intended_receipt, backup, digest)
        except self.transaction.Refused as exc:
            raise Blocked(str(exc)) from None

    def apply(self, tree, worker_fd, candidate, expected_receipt, *, on_prepared):
        try:
            return self.transaction.apply(tree, worker_fd, candidate, expected_receipt, on_prepared=on_prepared)
        except self.transaction.Refused as exc:
            raise LateNativeBlock(str(exc)) from None


def trusted_transaction(layout=MANAGED):
    """Load only the host's protected updater modules, never the Git tree."""
    home = Path('/usr/local/lib/urfd-ng')
    worker = home / 'approved_updates.py'
    if not sys.flags.isolated or Path(os.path.abspath(__file__)) != worker:
        raise Blocked('Run the trusted installed updater with python3 -I -B')
    if not Path('/run/systemd/system').is_dir():
        raise Blocked('Native systemd installation required')
    if layout not in (MANAGED, LIGHTTPD):
        raise Blocked('Invalid native update layout')
    modules = ('approved_updates.py', 'approved_update_git.py', 'approved_update_identity.py', 'approved_update_transaction.py',
               'approved_update_sandbox.py', 'maintenance.py', 'wizard.py', 'configure.py', 'https_setup.py')
    if layout == LIGHTTPD:
        modules += ('approved_update_lighttpd.py',)
    for name in modules:
        path = home / name
        trusted_parents(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            private_file(fd, 0, 0o644)
        finally:
            os.close(fd)
    # Ignore bytecode caches and environment-provided import paths. Only the
    # host-owned directory may provide the local modules.
    sys.dont_write_bytecode = True
    sys.pycache_prefix = '/dev/null'
    if str(home) not in sys.path:
        sys.path.insert(0, str(home))
    if layout == LIGHTTPD:
        import approved_update_lighttpd as legacy
        return legacy
    import approved_update_transaction as transaction
    return transaction


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    setup = commands.add_parser('configure', help='explicitly enroll the currently installed commit and SSH key')
    setup.add_argument('--installed', required=True, help='full lowercase Git commit already installed')
    setup.add_argument('--signing-key', type=Path, required=True, help='path to the independently verified SSH public key')
    setup.add_argument('--expected-fingerprint', required=True, help='publisher SSH SHA256 fingerprint verified out of band')
    setup.add_argument('--mode', choices=MODES, required=True)
    setup.add_argument('--layout', choices=(MANAGED, LIGHTTPD), default=MANAGED)
    preview = commands.add_parser('preview-lighttpd', help='show the signed first-install offer without installing')
    preview.add_argument('--signing-key', type=Path, required=True)
    preview.add_argument('--expected-fingerprint', required=True)
    offer = commands.add_parser('offer-lighttpd', help='verify the signed offer and source inventory; never installs')
    offer.add_argument('--signing-key', type=Path, required=True)
    offer.add_argument('--expected-fingerprint', required=True)
    bootstrap = commands.add_parser('bootstrap-lighttpd', help='install an exact signed first update for existing Lighttpd')
    bootstrap.add_argument('--signing-key', type=Path, required=True)
    bootstrap.add_argument('--expected-fingerprint', required=True)
    bootstrap.add_argument('--candidate', required=True)
    bootstrap.add_argument('--approval', required=True)
    bootstrap.add_argument('--confirm', required=True, choices=('INSTALL VERIFIED LIGHTTPD',))
    commands.add_parser('check', help='verify and publish status without applying any software')
    commands.add_parser('run', help='apply only if automatic mode or confirmed exact manual request permits it')
    commands.add_parser('disable', help='clear opt-in and pending request; does not manage the timer')
    recovery = commands.add_parser('reconcile', help='record the actual installed commit after inspecting a failed attempt')
    recovery.add_argument('--installed', required=True)
    recovery.add_argument('--confirm', required=True, choices=('INSPECTED',))
    legacy_recovery = commands.add_parser('recover-lighttpd', help='record a verified interrupted Lighttpd first install')
    legacy_recovery.add_argument('--candidate', required=True)
    legacy_recovery.add_argument('--approval', required=True)
    legacy_recovery.add_argument('--outcome', required=True, choices=('restored', 'installed'))
    legacy_recovery.add_argument('--confirm', required=True, choices=('INSPECTED LIGHTTPD',))
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.exit(1, 'Approved updates require root on the native host.\n')
    os.umask(0o077)
    try:
        worker = Worker(State(), GitSource(), Native(trusted_transaction()),
                        lighttpd=Native(trusted_transaction(LIGHTTPD)))
        if args.command == 'configure':
            if not valid_sha(args.installed):
                raise Blocked('Expected a full lowercase installed commit')
            key = public_key(args.signing_key, expected_fingerprint=args.expected_fingerprint)
            worker.configure(args.installed, key, args.mode, layout=args.layout)
            print(f'Approved updates enrolled in {args.mode} mode.')
        elif args.command in ('preview-lighttpd', 'offer-lighttpd'):
            key = public_key(args.signing_key, expected_fingerprint=args.expected_fingerprint)
            result = worker.bootstrap_lighttpd(BOOTSTRAP_ANCHOR, key, offer_only=args.command == 'offer-lighttpd')
            print(json.dumps(result, sort_keys=True))
        elif args.command == 'bootstrap-lighttpd':
            key = public_key(args.signing_key, expected_fingerprint=args.expected_fingerprint)
            result = worker.bootstrap_lighttpd(BOOTSTRAP_ANCHOR, key,
                                               args.candidate, args.approval)
            print(json.dumps(result, sort_keys=True))
        elif args.command == 'disable':
            worker.disable()
            print('Approved updates disabled; timer configuration unchanged.')
        elif args.command == 'reconcile':
            worker.reconcile(args.installed)
            print('Inspected installed revision recorded; the attempted commit will not be retried.')
        elif args.command == 'recover-lighttpd':
            result = worker.recover_lighttpd(args.candidate, args.approval, args.outcome)
            print(f'Verified Lighttpd recovery recorded: {result}. The attempted commit will not be retried.')
        else:
            status = worker.poll(apply=args.command == 'run')
            if status is None:
                print('Approved updates are disabled.')
            else:
                print(json.dumps(status, sort_keys=True))
                if worker.diagnostic:
                    print(worker.diagnostic, file=sys.stderr)
                return int(status['phase'] == 'failed' or
                           (args.command == 'check' and status['phase'] == 'blocked'))
    except Busy as exc:
        print(str(exc), file=sys.stderr)
        return int(args.command != 'run')
    except Blocked as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError):
        print('Approved update stopped on a local I/O or command error.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
