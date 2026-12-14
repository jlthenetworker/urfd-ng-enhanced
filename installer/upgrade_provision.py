"""Provision the host-owned approved updater from an already trusted source tree."""
import ctypes
import grp
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys

import approved_update_identity as identity
import approved_updates as updater

# Both layouts: keep in sync with approved_updates.trusted_transaction().
HELPERS = ('approved_updates.py', 'approved_update_git.py', 'approved_update_identity.py',
           'approved_update_transaction.py', 'approved_update_sandbox.py', 'approved_update_lighttpd.py',
           'maintenance.py', 'wizard.py', 'configure.py', 'https_setup.py')
UNITS = ('urf-approved-update.service', 'urf-approved-update.timer')
HELPER_SOURCES = tuple('installer/' + name for name in HELPERS)
UNIT_SOURCES = tuple('installer/systemd/' + name for name in UNITS)
_INSTALL_ROOT = Path('/')
_OWNER = _GROUP = 0
_MAX_FILE = 1024 * 1024
_USERADD = '/usr/sbin/useradd'
_NOLOGIN = '/usr/sbin/nologin'


class Refused(RuntimeError):
    """Provisioning cannot safely continue; the message gives the next step."""


def _prerequisites(missing):
    if os.geteuid() != 0:
        raise Refused('Updater provisioning needs administrator access on the reflector.')
    if sys.version_info < (3, 12):
        raise Refused('Updater provisioning needs Python 3.12 or newer at /usr/bin/python3.')
    if not Path('/run/systemd/system').is_dir():
        raise Refused('Updater provisioning needs a native systemd host.')
    tools = ('/usr/bin/python3', updater.GIT, updater.CURL, updater.SSH_KEYGEN, updater.PRLIMIT,
             updater.SYSTEMD_RUN, updater.BWRAP, '/usr/bin/systemctl', '/usr/bin/busctl',
             '/usr/bin/make', '/usr/bin/gcc', '/usr/bin/g++', '/usr/bin/pkg-config')
    if missing:
        tools += (_USERADD, _NOLOGIN)
    unavailable = [tool for tool in tools if not Path(tool).is_file() or not os.access(tool, os.X_OK)]
    if unavailable:
        raise Refused('Missing updater prerequisites: ' + ', '.join(unavailable) +
                      '. Install them through your operating system before retrying.')
    info = os.stat(updater.BWRAP)
    if info.st_uid != 0 or info.st_mode & 0o6022:
        raise Refused('Use the operating system’s trusted, non-setuid Bubblewrap; do not disable sandbox protections.')
    try:
        ctypes.CDLL('libseccomp.so.2')
    except OSError:
        raise Refused('Install the operating system’s libseccomp2 package before retrying.') from None
    try:
        build = subprocess.run(['/usr/bin/pkg-config', '--exists', 'libcurl', 'opus', 'openssl', 'libwebsockets'],
                               cwd='/', env=updater.clean_env('/'), stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise Refused('Could not check the native build prerequisites with pkg-config. Check that it works.') from None
    if build.returncode or not Path('/usr/include/nlohmann/json.hpp').is_file():
        raise Refused('Install the native build development packages before retrying: nlohmann-json3-dev, '
                      'libcurl4-gnutls-dev (or libcurl4-openssl-dev), libopus-dev, libssl-dev, and libwebsockets-dev.')


def _directory(path, *, installed):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or
            (installed and (info.st_uid != _OWNER or info.st_mode & 0o022))):
        raise Refused(f'Unsafe directory {path}; inspect it rather than replacing or following it.')


def _read(path, *, installed=False, protected=False):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= _MAX_FILE
                or (protected and (info.st_uid != _OWNER or info.st_mode & 0o7022))
                or (installed and (info.st_uid != _OWNER or info.st_gid != _GROUP
                                   or stat.S_IMODE(info.st_mode) != 0o644))):
            raise Refused(f'Unsafe updater file {path}; use a regular file with the required owner and permissions.')
        data = stream.read(_MAX_FILE + 1)
        if len(data) != info.st_size or os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns:
            raise Refused(f'Updater file changed while being read: {path}. Inspect the file and retry.')
        return data


def source_bytes(source: Path, relative: str, *, protected=False) -> bytes:
    """Read one fixed bundle member without following links inside the selected tree."""
    path = source / relative
    try:
        for directory in reversed(path.parents):
            if directory == source or source in directory.parents:
                _directory(directory, installed=protected)
        return _read(path, protected=protected)
    except OSError:
        raise Refused(f'Cannot read trusted source file {path}; use a complete, verified source tree.') from None


def _matches(path, expected):
    try:
        data = _read(path, installed=True)
    except FileNotFoundError:
        return False
    except OSError:
        raise Refused(f'Cannot safely read installed updater file {path}; inspect it before retrying.') from None
    if data != expected:
        raise Refused(f'Installed updater file {path} differs from the trusted source; nothing will overwrite it. '
                      'Have the maintainer review the existing installation before retrying.')
    return True


def _check_directory(path, *, optional=False):
    for directory in (*reversed(path.parents), path):
        if directory != _INSTALL_ROOT and _INSTALL_ROOT not in directory.parents:
            continue
        try:
            _directory(directory, installed=True)
        except FileNotFoundError:
            if optional and directory == path:
                return False
            raise Refused(f'Required installation directory {directory} does not exist.') from None
    return True


def _accounts():
    missing = []
    for name in (identity.GIT, identity.BUILD):
        try:
            try:
                item = pwd.getpwnam(name)
            except KeyError:
                try:
                    grp.getgrnam(name)
                except KeyError:
                    missing.append(name)
                    continue
                raise Refused(f'Existing group {name} has no matching updater account. Have an administrator '
                              'review it; provisioning will not reuse or modify it.') from None
            group = grp.getgrgid(item.pw_gid)
            if (item.pw_name != name or item.pw_uid <= 0 or item.pw_gid <= 0
                    or item.pw_shell not in identity.NON_LOGIN or group.gr_name != name
                    or grp.getgrnam(name).gr_gid != item.pw_gid or set(group.gr_mem) - {name}
                    or set(os.getgrouplist(name, item.pw_gid)) != {item.pw_gid}
                    or any(other.pw_name != name and (other.pw_uid == item.pw_uid or other.pw_gid == item.pw_gid)
                           for other in pwd.getpwall())):
                raise Refused(f'Existing account {name} needs a dedicated, distinct user and group ID, '
                              'a non-login shell and no extra groups. Have an administrator review it; '
                              'provisioning will not modify it.')
        except (KeyError, OSError):
            raise Refused(f'Cannot verify account or group {name}. Have an administrator inspect local accounts.') from None
    return missing


def _plan(source):
    lib = _INSTALL_ROOT / 'usr/local/lib/urfd-ng'
    units = _INSTALL_ROOT / 'etc/systemd/system'
    lib_exists = _check_directory(lib, optional=True)
    _check_directory(units)
    if lib_exists:
        extra = sorted(entry.name for entry in lib.iterdir() if entry.name not in HELPERS)
        if extra:
            raise Refused(f'Unexpected entry {lib / extra[0]} in the updater helper directory. '
                          'Have the maintainer inspect the directory before retrying.')
    files = [(lib / name, source_bytes(source, member, protected=True)) for name, member in zip(HELPERS, HELPER_SOURCES)]
    files += [(units / name, source_bytes(source, member, protected=True)) for name, member in zip(UNITS, UNIT_SOURCES)]
    absent = [(path, data) for path, data in files if not _matches(path, data)]
    missing = _accounts()
    _prerequisites(missing)
    return lib, absent, missing


def preflight(source: Path) -> None:
    """Check prerequisites and all planned inputs and destinations without changing the host."""
    try:
        _plan(source)
    except OSError as exc:
        raise Refused(f'Cannot check updater provisioning: {exc.strerror}. Inspect {exc.filename or "the host"}.') from None


def _add_account(name):
    try:
        result = subprocess.run([_USERADD, '--system', '--user-group', '--no-create-home', '--no-log-init',
                                 '--home-dir', '/nonexistent', '--shell', _NOLOGIN, name],
                                cwd='/', env=updater.clean_env('/'), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is None or result.returncode != 0:
        raise Refused(f'Could not create the dedicated account {name}. Have an administrator check local '
                      'account management, then retry with the same trusted bundle.')


def _install(path, data):
    # An unnamed inode leaves no extra path before publication and has exactly
    # one link afterward, even if the process dies before closing the fd.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open('.', os.O_TMPFILE | os.O_WRONLY, 0o600, dir_fd=directory)
        except OSError as exc:
            raise Refused(f'Cannot stage updater file in {path.parent}: {exc.strerror}. '
                          'The destination must support Linux O_TMPFILE.') from None
        with os.fdopen(fd, 'wb') as staged:
            staged.write(data)
            staged.flush()
            os.fchown(fd, _OWNER, _GROUP)
            os.fchmod(fd, 0o644)
            os.fsync(fd)
            try:
                # dst_dir_fd selects linkat; follow only our own procfs fd.
                os.link(f'/proc/self/fd/{fd}', path.name, dst_dir_fd=directory, follow_symlinks=True)
            except FileExistsError:
                if not _matches(path, data):
                    raise Refused(f'Updater file {path} changed during provisioning; inspect it and retry.') from None
        os.fsync(directory)
    finally:
        os.close(directory)
    if not _matches(path, data):
        raise Refused(f'Could not verify the new updater file {path}; inspect it before retrying.')


def provision(source: Path) -> None:
    """Recheck, create missing accounts and files, and verify; never run APT or systemctl."""
    try:
        lib, absent, missing = _plan(source)
    except OSError as exc:
        raise Refused(f'Cannot check updater provisioning: {exc.strerror}. Inspect {exc.filename or "the host"}.') from None
    try:
        for name in missing:
            if name in _accounts():
                _add_account(name)
        for name in (identity.GIT, identity.BUILD):
            try:
                identity.account(name)
            except identity.Refused:
                raise Refused(f'Cannot verify dedicated updater account {name}. Have an administrator '
                              'check both updater accounts; no helper files were written.') from None
        if not _check_directory(lib, optional=True):
            try:
                lib.mkdir(mode=0o755)
                updater.sync_directory(lib.parent)
            except FileExistsError:
                pass
            _check_directory(lib)
        for path, data in absent:
            _check_directory(path.parent)
            _install(path, data)
        # A prior process may have died after linking or mkdir but before
        # syncing the parent. Persist matching entries before enrollment.
        for directory in (lib, lib.parent, _INSTALL_ROOT / 'etc/systemd/system'):
            updater.sync_directory(directory)
    except OSError as exc:
        raise Refused(f'Updater provisioning stopped: {exc.strerror}. Inspect {exc.filename or "the host"}; '
                      'some dedicated accounts or updater files may already have been created. '
                      'After resolving the problem, retry with the same trusted bundle.') from None
