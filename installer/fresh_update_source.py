"""Reconstruct the trusted local revision without reading working-tree inputs."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import pwd
import stat
import tempfile

import approved_updates as updater


def verify_object(kind, oid, data):
    header = f'{kind} {len(data)}\0'.encode('ascii')
    if hashlib.sha1(header + data).hexdigest().encode('ascii') != oid:
        raise updater.Blocked('Local Git object does not match the specified revision')
    return data


CLONE_ADVICE = ('Clone the repository as your login user without sudo (for example in your home '
                'folder) and run ./setup.sh from there, or answer no to signed updates.')


def account(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f'UID {uid}'


def require_owned_clone(checkout, uid):
    """Explain the two common reasons hardened host Git refuses a checkout.

    Host Git runs without user or system configuration, so its ownership check
    cannot be relaxed by safe.directory and must not be. Report the cause
    instead of Git's suppressed diagnostics.
    """
    git_dir = checkout / '.git'
    try:
        info = git_dir.lstat()
    except FileNotFoundError:
        info = None
    if info is None or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise updater.Blocked(f'{checkout} is not a Git clone, so its installer revision cannot be '
                              f'verified. {CLONE_ADVICE}')
    for path in (checkout, git_dir):
        owner = path.stat().st_uid
        if owner != uid:
            raise updater.Blocked(f'{path} is owned by {account(owner)}, but setup is running as '
                                  f'{account(uid)}; Git will not read it. {CLONE_ADVICE}')


def current_revision(checkout, *, parent=Path('/var/tmp')):
    require_owned_clone(checkout, os.geteuid())
    with tempfile.TemporaryDirectory(prefix='urfd-fresh-', dir=parent) as tmp:
        repo = updater.GitRepository(Path(tmp), 'file', reviewed_repo=checkout)
        try:
            revision = repo.git('rev-parse', '--verify', 'HEAD^{commit}').strip().decode('ascii')
        except updater.Blocked as error:
            raise updater.Blocked(f'Cannot read the installer revision from {checkout}: {error}. '
                                  f'{CLONE_ADVICE}') from error
        if not updater.valid_sha(revision):
            raise updater.Blocked('Cannot identify the reviewed installer revision.')
        return revision


@contextmanager
def snapshot(checkout, revision, *, parent=Path('/var/tmp'), identity=None):
    if not updater.valid_sha(revision):
        raise updater.Blocked('Approved updates require the exact full lowercase installed commit')
    # This is a trusted local repository, not an updater transport. Its working
    # tree, index, attributes and checkout filters are not build inputs.
    with tempfile.TemporaryDirectory(prefix='urfd-fresh-', dir=parent) as tmp:
        work = Path(tmp)
        repo = updater.GitRepository(work, 'file', reviewed_repo=checkout, reviewed_identity=identity)
        if repo.git('rev-parse', '--verify', 'HEAD^{commit}').strip() != revision.encode('ascii'):
            raise updater.Blocked('Use the trusted checkout of the exact specified commit')
        oid = revision.encode('ascii')
        commit = verify_object('commit', oid, repo.git('cat-file', 'commit', oid, limit=updater.MAX_COMMIT_BYTES))
        tree_id, _ = updater.commit_links(commit)
        entries = updater.source_tree(tree_id, lambda oid, budget: verify_object(
            'tree', oid, repo.git('cat-file', 'tree', oid, limit=budget)))
        tree = work / 'checkout'
        tree.mkdir(mode=0o700)
        for (name, (executable, oid)), data in zip(entries.items(), repo.blobs(entries), strict=True):
            verify_object('blob', oid, data)
            path = tree / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
                os.fchmod(output.fileno(), 0o700 if executable else 0o600)
        yield tree
