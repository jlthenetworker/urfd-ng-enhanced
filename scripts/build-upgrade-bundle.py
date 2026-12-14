#!/usr/bin/python3
"""Build an offline existing-reflector upgrade bundle from maintainer-reviewed inputs."""
import argparse
import gzip
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

# Run only this checked-out builder's own code, never Python from --source.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'installer'))
import upgrade_provision as provision
import approved_updates as updater

TOP = 'urfd-ng-upgrade'
FILES = (*provision.HELPER_SOURCES, *provision.UNIT_SOURCES,
         'upgrade-existing.py', 'installer/upgrade_provision.py', 'installer/legacy_supervisor_upgrade.py',
         'installer/upgrade_web_check.py',
         'supervisor/urf-config-supervisor.py', 'supervisor/activation-engine.py',
         'supervisor/urf-config-supervisor.service', 'LICENSE')


def archive_release(source, key, fingerprint, candidate, approval, output):
    if not updater.valid_sha(candidate) or candidate == '0' * 40:
        raise provision.Refused('Supply the exact reviewed commit: 40 lowercase hexadecimal characters.')
    if not updater.valid_sha(approval) or approval == '0' * 40:
        raise provision.Refused('Supply the exact signed annotated tag object ID: 40 lowercase hexadecimal characters.')
    try:
        pin = updater.public_key(key, expected_fingerprint=fingerprint)
    except updater.Blocked as exc:
        raise provision.Refused(str(exc)) from None
    except (OSError, subprocess.SubprocessError):
        raise provision.Refused('Could not read or validate the publisher public key. Supply a regular SSH '
                                'public-key file and make sure openssh-client is available.') from None

    members = {name: provision.source_bytes(source, name) for name in FILES}
    members['upgrade-publisher.pub'] = pin.encode('ascii') + b'\n'
    release = {'format': 1, 'candidate': candidate, 'approval': approval, 'fingerprint': fingerprint}
    members['upgrade-release.json'] = (json.dumps(release, separators=(',', ':')) + '\n').encode('ascii')

    with tempfile.NamedTemporaryFile(dir=output.parent, prefix='.upgrade-bundle-') as staged:
        with gzip.GzipFile(fileobj=staged, filename='', mode='wb', mtime=0) as zipped:
            with tarfile.open(fileobj=zipped, mode='w', format=tarfile.USTAR_FORMAT) as archive:
                for name in ('', '/installer', '/installer/systemd', '/supervisor'):
                    directory = tarfile.TarInfo(TOP + name)
                    directory.type = tarfile.DIRTYPE
                    directory.mode = 0o755
                    archive.addfile(directory)
                for name, data in sorted(members.items()):
                    member = tarfile.TarInfo(f'{TOP}/{name}')
                    member.size = len(data)
                    member.mode = 0o644
                    archive.addfile(member, io.BytesIO(data))
        staged.flush()
        os.fsync(staged.fileno())
        try:
            os.link(staged.name, output, follow_symlinks=False)
        except FileExistsError:
            raise provision.Refused(f'Output {output} already exists; choose a new archive path.') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='trusted local source tree, reviewed separately')
    parser.add_argument('--publisher-key', type=Path, required=True, help='SSH publisher public key file, never private')
    parser.add_argument('--fingerprint', required=True, help='independently verified SHA256 fingerprint of the key')
    parser.add_argument('--candidate', required=True, help='full commit ID of the reviewed release')
    parser.add_argument('--approval', required=True, help='full object ID of the verified annotated approval tag')
    parser.add_argument('--output', type=Path, required=True, help='new .tar.gz output path')
    args = parser.parse_args()
    try:
        archive_release(args.source, args.publisher_key, args.fingerprint, args.candidate, args.approval, args.output)
    except provision.Refused as exc:
        parser.exit(1, f'Bundle not built: {exc}\n')
    except OSError as exc:
        parser.exit(1, f'Bundle not built: {exc.strerror}. Inspect {exc.filename or args.output}.\n')
    print(f'Created {args.output}. Authenticate the archive through your trusted release process before distribution.')


if __name__ == '__main__':
    main()
