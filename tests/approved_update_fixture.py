"""Sign synthetic test approvals with the fixture's own ephemeral SSH key."""

from pathlib import Path
import subprocess
import sys

DIGEST_TOOL = Path(__file__).resolve().parents[1] / 'installer/approved_update_digest.py'


def approve_fixture(git, repo, name, label, target='HEAD', *, force=False):
    repo = repo.resolve(strict=True)
    if (repo.name != 'repo' or (repo / '.git').is_symlink() or not (repo / '.git').is_dir()
            or git('rev-parse', '--show-toplevel') != str(repo) or git('remote')):
        raise ValueError('Expected a local scratch fixture repository with no remotes')
    key = Path(git('config', '--local', '--get', 'user.signingkey'))
    if (key not in (repo / 'key', repo.parent / 'fixture-signing-key')
            or key.resolve(strict=True) != key or not key.is_file()):
        raise ValueError('Expected a synthetic fixture signing key')
    sha = git('rev-parse', '--verify', '--end-of-options', target + '^{commit}')
    field = subprocess.run((sys.executable, '-I', '-B', str(DIGEST_TOOL), '--repo', str(repo), sha),
                           cwd=repo, env={'PATH': '/usr/bin:/bin', 'TMPDIR': str(repo.parent)},
                           text=True, capture_output=True, check=True, timeout=20).stdout.rstrip('\n')
    flags = ('-f',) if force else ()
    return git('tag', '-s', *flags, '-m', field, '-m', label, name, sha)
