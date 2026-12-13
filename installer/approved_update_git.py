"""Throwaway offline Git/SSH boundary; never import or execute fetched code.

Install alongside approved_updates.py as trusted root-owned 0644 code. Production
launches use the dedicated, non-login urf-update-git account/group. The helper
is passed to bubblewrap by descriptor; no host checkout/state path is mounted.
"""
from contextlib import ExitStack, contextmanager
import ctypes
import errno
import os
from pathlib import Path

from selectors import DefaultSelector, EVENT_READ, EVENT_WRITE
import stat
import subprocess
import sys
import time

ACCOUNT = 'urf-update-git'
INNER_ID = 65534
WORK_BYTES = 256 * 1024 * 1024
PR_GET_NO_NEW_PRIVS = 39


class Refused(RuntimeError):
    """The bounded sandbox could not provide the requested result."""


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise Refused('Offline Git sandbox exceeded its time budget')
    return seconds


def _deny_sockets(fd):
    # Namespace separation also keeps host loopback and abstract UNIX sockets
    # out of view. Deny socket creation outright, including non-IP families and
    # io_uring, which would otherwise bypass the socket syscall filter.
    seccomp = ctypes.CDLL('libseccomp.so.2')
    seccomp.seccomp_init.argtypes = (ctypes.c_uint32,)
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_release.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    seccomp.seccomp_rule_add.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint)
    seccomp.seccomp_export_bpf.argtypes = (ctypes.c_void_p, ctypes.c_int)
    filter_context = seccomp.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not filter_context:
        raise Refused('Offline Git sandbox could not allocate the network syscall filter')
    try:
        for name in (b'socket', b'socketpair', b'io_uring_setup', b'socketcall'):
            number = seccomp.seccomp_syscall_resolve_name(name)
            if name == b'socketcall' and number < 0:
                continue  # Only used on architectures with multiplexed socket syscalls.
            if number == -1 or seccomp.seccomp_rule_add(filter_context, 0x00050000 | errno.EPERM, number, 0):
                raise Refused('Offline Git sandbox could not deny network syscalls')
        if seccomp.seccomp_export_bpf(filter_context, fd):
            raise Refused('Offline Git sandbox could not export the network syscall filter')
    finally:
        seccomp.seccomp_release(filter_context)
    os.lseek(fd, 0, os.SEEK_SET)


@contextmanager
def _sandbox(bwrap, identity, stage, files, *args):
    info = os.stat(bwrap)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o6022):
        raise Refused('Offline Git sandbox requires a trusted non-setuid bubblewrap')
    if identity is None:
        from approved_update_identity import account, Refused as InvalidIdentity
        try:
            if os.getresuid() != (0, 0, 0):
                raise InvalidIdentity('Host worker must drop from root to the dedicated Git identity')
            uid, gid = account(ACCOUNT)
        except InvalidIdentity as exc:
            raise Refused(str(exc)) from None
    else:  # Non-CLI test injection; never permits root.
        uid, gid = identity
    if uid <= 0 or gid <= 0:
        raise Refused('Offline Git sandbox requires a non-root user and group')
    drop = {} if os.getresuid() == (uid,) * 3 and os.getresgid() == (gid,) * 3 else {
        'user': uid, 'group': gid, 'extra_groups': []}
    with ExitStack() as stack:
        entry = stack.enter_context(Path(__file__).open('rb'))
        seccomp = stack.enter_context(os.fdopen(os.memfd_create('urf-offline-seccomp'), 'r+b'))
        _deny_sockets(seccomp.fileno())
        fds = [entry.fileno(), seccomp.fileno()]
        argv = ['/usr/bin/prlimit', '--core=0', '--nofile=64', '--memlock=0',
                '--as=536870912', '--cpu=60', '--nproc=32' if identity is None else '--nproc=256',
                f'--fsize={WORK_BYTES}', '--', bwrap, '--unshare-all', '--unshare-user', '--cap-drop', 'ALL',
                '--disable-userns', '--new-session', '--die-with-parent',
                '--seccomp', str(seccomp.fileno()),
                '--uid', str(INNER_ID), '--gid', str(INNER_ID), '--clearenv',
                '--setenv', 'LC_ALL', 'C', '--setenv', 'PATH', '/usr/bin',
                '--setenv', 'HOME', '/work', '--setenv', 'TMPDIR', '/work',
                '--dev', '/dev', '--remount-ro', '/dev',
                '--size', str(WORK_BYTES), '--tmpfs', '/work', '--chmod', '1777', '/work']
        # Only the distro runtime is visible, not host /etc, /home, /run,
        # /proc, /sys, /usr/local, state, or sockets.
        for path in ('/usr/bin', '/usr/lib', '/usr/lib64', '/bin', '/lib', '/lib64'):
            if os.path.islink(path):
                argv.extend(('--symlink', os.readlink(path), path))
            elif os.path.isdir(path):
                argv.extend(('--ro-bind', path, path))
        argv.extend(('--perms', '0444', '--ro-bind-data', str(entry.fileno()), '/entry.py'))
        if stage == 'verify':  # OpenSSH requires getpwuid(); never mount host /etc.
            files = (*files, ('etc/passwd', b'gitverify:x:65534:65534::/work:/nonexistent\n'))
        for name, content in files:
            stream = stack.enter_context(os.fdopen(os.memfd_create('urf-offline-git'), 'w+b'))
            stream.write(content)
            stream.seek(0)
            fds.append(stream.fileno())
            argv.extend(('--perms', '0444', '--ro-bind-data', str(stream.fileno()), '/' + name))
        argv.extend(('--remount-ro', '/', '--chdir', '/work', '--', '/usr/bin/python3', '-I', '-B', '-S',
                     '/entry.py', stage, *args))
        yield argv, {'cwd': '/', 'env': {}, 'pass_fds': tuple(fds), 'umask': 0o077,
                     'stderr': subprocess.DEVNULL, **drop}


@contextmanager
def _process(bwrap, identity, stage, files=(), args=(), *, stdout=subprocess.PIPE):
    try:
        with _sandbox(bwrap, identity, stage, files, *args) as (argv, options):
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=stdout, **options)
        try:
            yield process
        finally:
            # Bubblewrap's pid namespace and parent-death handling reap even
            # background descendants; do not wait on a sandbox-owned pipe.
            process.kill()
            process.wait(timeout=5)
            if process.stdin is not None:
                process.stdin.close()
            if process.stdout is not None:
                process.stdout.close()
    except (OSError, subprocess.SubprocessError):
        raise Refused('Offline Git sandbox unavailable or exceeded its time budget') from None


def verify(bwrap, identity, deadline, payload, signature, signers):
    # Independent invocation: no Git repo, process, output fd, configuration or
    # writable object storage survives into this OpenSSH verification boundary.
    with _process(bwrap, identity, 'verify', (('signature', signature), ('allowed', signers)),
                  stdout=subprocess.DEVNULL) as process:
        process.communicate(payload, timeout=remaining(deadline))
        return process.returncode == 0


@contextmanager
def objects(bwrap, identity, deadline, pack, max_pack):
    with _process(bwrap, identity, 'objects', (('input.pack', pack),), (str(max_pack),)) as process:
        reader = ObjectReader(process, deadline)
        if reader.read(3) != b'OK\n':
            raise Refused('Offline Git sandbox refused the pack')
        yield reader


class ObjectReader:
    def __init__(self, process, deadline):
        self.stdin = process.stdin.fileno()
        self.stdout = process.stdout.fileno()
        self.deadline = deadline
        self.buffer = bytearray()
        os.set_blocking(self.stdin, False)
        os.set_blocking(self.stdout, False)

    def _ready(self, fd, event):
        with DefaultSelector() as selector:
            selector.register(fd, event)
            if not selector.select(remaining(self.deadline)):
                raise Refused('Offline Git sandbox exceeded its time budget')

    def request(self, oid):
        self._ready(self.stdin, EVENT_WRITE)
        if os.write(self.stdin, oid + b'\n') != len(oid) + 1:
            raise Refused('Incomplete offline Git request')

    def _receive(self):
        self._ready(self.stdout, EVENT_READ)
        data = os.read(self.stdout, 65536)
        if not data:
            raise Refused('Offline Git sandbox unavailable or rejected the pack or object')
        return data

    def read(self, size):
        while len(self.buffer) < size:
            self.buffer.extend(self._receive())
        value = bytes(memoryview(self.buffer)[:size])
        del self.buffer[:size]
        return value

    def header(self):
        while (end := self.buffer.find(b'\n')) < 0 and len(self.buffer) < 128:
            self.buffer.extend(self._receive())
        if not 0 <= end < 128:
            raise Refused('Invalid offline Git object header')
        return self.read(end + 1)[:-1]


def _inside(stage, *args):
    if (os.getresuid() != (INNER_ID,) * 3 or os.getresgid() != (INNER_ID,) * 3
            or os.getppid() != 1  # The fresh PID namespace has a Bubblewrap reaper.
            or ctypes.CDLL(None).prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0) != 1):
        raise Refused('Offline Git sandbox identity or isolation proof failed')
    os.closerange(3, 64)
    if stage == 'verify' and not args:
        os.execv('/usr/bin/ssh-keygen', ('ssh-keygen', '-Y', 'verify', '-f', '/allowed',
                                        '-I', 'urfd-approved-update', '-n', 'git', '-s', '/signature'))
    if stage != 'objects' or len(args) != 1:
        raise Refused('Unknown offline Git sandbox operation')
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_SYSTEM='/dev/null',
               GIT_CONFIG_GLOBAL='/dev/null', GIT_ATTR_NOSYSTEM='1', GIT_NO_REPLACE_OBJECTS='1',
               GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='')
    git = ['/usr/bin/git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.attributesFile=/dev/null',
           '-c', 'gc.auto=0', '-c', 'core.packedGitLimit=32m', '-c', 'core.packedGitWindowSize=4m',
           '--git-dir=/work/objects.git']
    subprocess.run([*git, 'init', '--bare', '--template=', '--object-format=sha1'],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, env=env, check=True)
    with open('/input.pack', 'rb') as pack:
        subprocess.run([*git, 'index-pack', '--stdin', '--strict', '--threads=1',
                        '--max-input-size=' + args[0]], stdin=pack, stdout=subprocess.DEVNULL,
                       env=env, check=True)
    os.write(1, b'OK\n')
    os.execve(git[0], [*git, 'cat-file', '--batch'], env)


if __name__ == '__main__':
    _inside(*sys.argv[1:])
