"""Pinned, unprivileged build and checker boundary for host-owned maintenance.

Running this file as a script is only for the trusted bubblewrap inner entry.
Do not import the candidate or mount its checkout (or any native state) inside.
"""
from contextlib import ExitStack
import ctypes
import io
import os
from pathlib import Path

import stat
import struct
import subprocess
import sys
import tarfile
import tempfile

BWRAP = '/usr/bin/bwrap'
PRLIMIT = '/usr/bin/prlimit'
ACCOUNT = 'urf-update-build'
SANDBOX_ID = 65534
PR_SET_DUMPABLE = 4
MAX_BINARY = 32 * 1024 * 1024
MAX_PROCESSES = 24
BUILD_TIMEOUT = 7200
CHECK_TIMEOUT = 60
ELF = b'\x7fELF'


def _account():
    from approved_update_identity import account
    if os.getresuid() != (0, 0, 0):
        raise RuntimeError('Host worker must drop from root to the dedicated build identity')
    info = os.stat(BWRAP)
    if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o6022:
        raise RuntimeError('Candidate build requires a trusted non-setuid bubblewrap')
    return account(ACCOUNT)


def _namespace(kind):
    return os.readlink('/proc/self/ns/' + kind)


def _run(stage, inputs, *, timeout) -> tuple[bytes, ...] | None:
    uid, gid = _account()
    if not uid or not gid:
        raise RuntimeError('Approved update sandbox cannot use a root identity')
    # Pass only the trusted runner and explicit input streams to bubblewrap.
    # A dedicated host UID makes RLIMIT_NPROC effective even on root worker runs.
    with ExitStack() as stack:
        runner = stack.enter_context(Path(__file__).open('rb'))
        output = stack.enter_context(tempfile.TemporaryFile())
        argv = [PRLIMIT, '--core=0', '--memlock=0', '--nofile=128', f'--nproc={MAX_PROCESSES}',
                '--as=1073741824', f'--cpu={timeout}', f'--fsize={2 * MAX_BINARY + 8}', '--',
                BWRAP, '--unshare-all', '--unshare-user', '--disable-userns', '--new-session',
                '--die-with-parent', '--uid', str(SANDBOX_ID), '--gid', str(SANDBOX_ID),
                '--clearenv', '--setenv', 'PATH', '/usr/bin:/bin', '--setenv', 'LC_ALL', 'C',
                '--setenv', 'HOME', '/work', '--setenv', 'TMPDIR', '/work',
                '--proc', '/proc', '--remount-ro', '/proc', '--dev', '/dev', '--remount-ro', '/dev',
                '--size', str(512 * 1024 * 1024), '--tmpfs', '/work', '--chmod', '1777', '/work',
                '--symlink', '/work', '/tmp']
        # Mount only the OS toolchain/sysroot, not /usr/local, /etc, home, or native data.
        for path in ('/usr/bin', '/usr/include', '/usr/lib', '/usr/lib64', '/usr/libexec',
                     '/usr/share/pkgconfig', '/bin', '/lib', '/lib64'):
            if os.path.islink(path):
                argv.extend(('--symlink', os.readlink(path), path))
            elif os.path.isdir(path):
                argv.extend(('--ro-bind', path, path))
        inherited = [runner.fileno()]
        argv.extend(('--perms', '0444', '--ro-bind-data', str(runner.fileno()), '/entry.py'))
        for name, mode, stream in inputs:
            stream.seek(0)
            inherited.append(stream.fileno())
            # An executable needs a linked path for pathname-based exec
            # policy. Bubblewrap unlinks the backing inode of --ro-bind-data;
            # --file instead creates it on the private root remounted below.
            copy = '--file' if stage == 'check' and name == 'inicheck' else '--ro-bind-data'
            argv.extend(('--perms', mode, copy, str(stream.fileno()), '/' + name))
        argv.extend(('--remount-ro', '/', '--chdir', '/work', '--', '/usr/bin/python3', '-I', '-B', '-S',
                     '/entry.py', stage, _namespace('net'), _namespace('pid')))
        drop = {} if os.getresuid() == (uid,) * 3 and os.getresgid() == (gid,) * 3 else {
            'user': uid, 'group': gid, 'extra_groups': []}
        try:
            status = subprocess.run(argv, cwd='/', env={}, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.DEVNULL, pass_fds=tuple(inherited),
                                    timeout=timeout, umask=0o077, **drop)
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError(f'Candidate {stage} sandbox unavailable or timed out') from None
        if status.returncode:
            raise RuntimeError(f'Candidate {stage} sandbox refused or failed')
        if stage == 'build':
            return _read_outputs(output)


def _read_outputs(stream):
    stream.seek(0)
    outputs = []
    for _ in range(2):
        size_bytes = stream.read(4)
        if len(size_bytes) != 4:
            raise RuntimeError('Incomplete candidate build artifacts')
        size, = struct.unpack('!I', size_bytes)
        if not len(ELF) < size <= MAX_BINARY:
            raise RuntimeError('Invalid candidate build artifact length')
        data = stream.read(size)
        if len(data) != size or not data.startswith(ELF):
            raise RuntimeError('Candidate build artifact is not an ELF executable')
        outputs.append(data)
    if stream.read(1):
        raise RuntimeError('Unexpected build output')
    return tuple(outputs)


def build(sources) -> tuple[bytes, bytes]:
    # Use a worker-generated archive of fixed regular files; no candidate archive,
    # executable mode, owner metadata, or links are interpreted by the host.
    with tempfile.TemporaryFile() as source:
        with tarfile.open(fileobj=source, mode='w') as archive:
            for name, data in sources.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o600
                archive.addfile(info, io.BytesIO(data))
        outputs = _run('build', [('source.tar', '0444', source)], timeout=BUILD_TIMEOUT)
        if outputs is None or len(outputs) != 2:
            raise RuntimeError('Missing candidate build artifacts')
        return outputs[0], outputs[1]


def check(binary, ini):
    # Separate sandbox: no build processes, no writable artifact mount, and no
    # logs or other output from the process holding the operator's private INI.
    with tempfile.TemporaryFile() as executable, tempfile.TemporaryFile() as config:
        executable.write(binary)
        config.write(ini)
        _run('check', [('inicheck', '0555', executable), ('urfd.ini', '0444', config)], timeout=CHECK_TIMEOUT)


def _inside(stage, host_net, host_pid):
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
    if (os.getresuid() != (SANDBOX_ID,) * 3 or os.getresgid() != (SANDBOX_ID,) * 3
            or status['NoNewPrivs'].strip() != '1'
            or any(int(status[key].strip(), 16) for key in ('CapInh', 'CapPrm', 'CapEff', 'CapAmb'))
            or _namespace('net') == host_net or _namespace('pid') == host_pid):
        raise RuntimeError('Sandbox identity, privilege or namespace proof failed')
    # Do not let the build read the collector's stdout via /proc/<pid>/fd/1.
    if ctypes.CDLL(None).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise RuntimeError('Could not protect sandbox artifact collector')
    os.closerange(3, 128)  # No setup or input descriptors are needed after the mounts.
    if stage == 'check':
        os.dup2(2, 1)  # stderr already points to /dev/null; do not expose the output file
        os.execv('/inicheck', ('inicheck', '-q', '/urfd.ini'))
    if stage != 'build':
        raise RuntimeError('Unknown sandbox operation')
    with tarfile.open('/source.tar') as archive:
        # Archive is constructed by build() with fixed regular entries only.
        archive.extractall('/work', filter='data')
    subprocess.run(['/usr/bin/make', '-B', '-j1', 'CC=/usr/bin/gcc', 'CXX=/usr/bin/g++',
                    'DHT=false', 'CRED_SQLITE=false', 'CRED_MYSQL=false',
                    'CRED_PGSQL=false', 'urfd', 'inicheck'], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for name in ('urfd', 'inicheck'):
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o7000
                    or not info.st_mode & stat.S_IXUSR or not len(ELF) < info.st_size <= MAX_BINARY):
                raise RuntimeError('Unsafe candidate build artifact')
            data = stream.read(info.st_size + 1)
            if len(data) != info.st_size or not data.startswith(ELF):
                raise RuntimeError('Invalid candidate build artifact')
            sys.stdout.buffer.write(struct.pack('!I', len(data)))
            sys.stdout.buffer.write(data)


if __name__ == '__main__':
    _inside(*sys.argv[1:])
