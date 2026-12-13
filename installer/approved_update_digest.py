#!/usr/bin/python3
"""Print the signed-tag inventory line for a reviewed local Git commit.

Run this tool (and its sibling updater module) from trusted maintainer code,
not from the candidate checkout. It reads committed objects; it never checks
out, fetches, or signs anything.
"""

import argparse
from pathlib import Path
import sys
import tempfile

# Python -I omits the script directory. Use only the trusted sibling module.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import approved_updates as update


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path, help='trusted local repository root')
    parser.add_argument('commit', help='full reviewed 40-digit lowercase Git commit ID')
    args = parser.parse_args()
    if not update.valid_sha(args.commit):
        parser.error('expected the full lowercase Git commit ID')
    try:
        reviewed = args.repo.resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix='urf-source-sha256-') as scratch:
            repo = update.GitRepository(Path(scratch), 'file', reviewed_repo=reviewed)
            if repo.git('rev-parse', '--show-object-format', '--show-prefix') != b'sha1\n\n':
                raise update.Blocked('Expected the root of a local SHA-1 Git repository')
            if repo.git('cat-file', '-t', args.commit) != b'commit\n':
                raise update.Blocked('Expected an exact Git commit object, not a tag')
            raw = repo.git('cat-file', 'commit', args.commit, limit=update.MAX_COMMIT_BYTES)
            tree, _ = update.commit_links(raw)
            entries = update.source_tree(tree, lambda oid, limit: repo.git(
                'cat-file', 'tree', oid.decode('ascii'), limit=limit))
            digest = update.inventory_sha256(repo, entries)
    except (OSError, update.Blocked) as exc:
        parser.exit(1, f'Cannot generate Source-SHA256: {exc}\n')
    print(f'Source-SHA256: {digest}')


if __name__ == '__main__':
    main()
