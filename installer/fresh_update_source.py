"""Reconstruct the trusted local revision without reading working-tree inputs."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import tempfile

import approved_updates as updater


def verify_object(kind, oid, data):
    header = f'{kind} {len(data)}\0'.encode('ascii')
    if hashlib.sha1(header + data).hexdigest().encode('ascii') != oid:
        raise updater.Blocked('Local Git object does not match the specified revision')
    return data


def current_revision(checkout, *, parent=Path('/var/tmp')):
    with tempfile.TemporaryDirectory(prefix='urfd-fresh-', dir=parent) as tmp:
        repo = updater.GitRepository(Path(tmp), 'file', reviewed_repo=checkout)
        revision = repo.git('rev-parse', '--verify', 'HEAD^{commit}').strip().decode('ascii')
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
