"""Prepare the distro Bubblewrap prerequisite on opted-in hosted CI only."""
import os
from pathlib import Path
import stat
import subprocess
import sys

# Python -I does not add the script directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import approved_update_hosted as hosted
sys.path.pop(0)

OPT_IN = 'URF_APPROVED_UPDATE_HOSTED_SANDBOX'
BWRAP = Path('/usr/bin/bwrap')
USERNS_RESTRICTION = Path('/proc/sys/kernel/apparmor_restrict_unprivileged_userns')
PROFILE = Path('/usr/share/apparmor/extra-profiles/bwrap-userns-restrict')


def trusted_file(path):
    info = path.lstat()
    hosted.require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o6022,
                   f'Expected a trusted package file: {path}')


def probe(uid, gid):
    # Run only an inert distro binary. No repository inputs, services, or secrets.
    # Use the same user/network namespace setup as both updater boundaries.
    trusted_file(BWRAP)
    return subprocess.run([
        BWRAP, '--unshare-all', '--unshare-user', '--disable-userns', '--cap-drop', 'ALL',
        '--new-session', '--die-with-parent', '--uid', '65534', '--gid', '65534',
        '--clearenv', '--ro-bind', '/usr', '/usr', '--symlink', 'usr/lib', '/lib',
        '--symlink', 'usr/lib64', '/lib64', '--dev', '/dev', '--remount-ro', '/dev',
        '--size', '8388608', '--tmpfs', '/work', '--chmod', '1777', '/work',
        '--remount-ro', '/', '--chdir', '/work', '--', '/usr/bin/true',
    ], user=uid, group=gid, extra_groups=[], cwd='/', env={'LC_ALL': 'C'},
       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15)


def load_packaged_profile():
    trusted_file(PROFILE)
    # Add the Ubuntu-supplied profile for /usr/bin/bwrap only. Do not replace
    # a loaded profile, set a global sysctl, or weaken the updater's isolation.
    hosted.command('/usr/sbin/apparmor_parser', '--add', '--skip-cache', PROFILE)


def prepare(uid, gid):
    hosted.require(uid > 0 and gid > 0, 'The Bubblewrap prerequisite must be probed as a non-root user')
    result = probe(uid, gid)
    if result.returncode:
        original = result.stderr.decode('utf-8', 'replace').strip()[:400]
        hosted.require(USERNS_RESTRICTION.is_file() and USERNS_RESTRICTION.read_text().strip() == '1',
                       f'Bubblewrap sandbox prerequisite failed: {original}')
        print(f'Initial Bubblewrap probe failed with AppArmor user namespace restriction enabled: {original}',
              flush=True)
        load_packaged_profile()
        result = probe(uid, gid)
        error = result.stderr.decode('utf-8', 'replace').strip()[:400]
        hosted.require(result.returncode == 0, f'Bubblewrap probe failed after loading the Ubuntu profile: {error}')
    print('[PASS] Non-root Bubblewrap setup with isolated namespaces', flush=True)


def main():
    hosted.require_hosted(OPT_IN)
    hosted.require(os.getegid() == 0, 'Root group required')
    prepare(int(os.environ['SUDO_UID']), int(os.environ['SUDO_GID']))


if __name__ == '__main__':
    try:
        main()
    except (hosted.CheckFailed, OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f'Hosted sandbox prerequisite: {exc}')
