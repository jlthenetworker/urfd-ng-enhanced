#!/usr/bin/env python3
"""Native failed-update rollback acceptance. Disposable review installation ONLY.

Injects a reflector binary that exits immediately into a real maintenance
update, then requires: the update raises, every manifest-managed file is
restored byte-for-byte (manifest verify passes), the INI and health policy are
unchanged, and all three services return healthy.
"""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'installer'))
sys.path.insert(0, str(ROOT / 'tests'))
from native_activation_acceptance import disposable, require, ok  # noqa: E402
import maintenance  # noqa: E402
import wizard as w  # noqa: E402


def main():
    require(os.geteuid() == 0 and disposable(),
            'Disposable GitHub-hosted runner or acknowledged disposable container only')
    ini_before = hashlib.sha256((w.DATA / 'urfd.ini').read_bytes()).hexdigest()
    policy_before = hashlib.sha256((w.STATE / 'health-policy.json').read_bytes()).hexdigest()
    files = maintenance.verify()
    maintenance.baseline()
    current = {p: p.read_bytes() for p in files if p in (w.BIN, w.CHECK, w.SUP, w.STATE / 'activation-engine.py') or w.WEB in p.parents}
    broken = dict(current)
    broken[w.BIN] = b'#!/bin/sh\necho injected-update-failure >&2\nexit 70\n'
    failed = False
    with maintenance.locked():
        try:
            maintenance.update(files, broken)
        except RuntimeError as exc:
            failed = 'Startup health check failed' in str(exc)
    require(failed, 'Injected broken update did not fail as expected')
    maintenance.verify()
    maintenance.baseline()
    require(hashlib.sha256((w.DATA / 'urfd.ini').read_bytes()).hexdigest() == ini_before, 'INI changed')
    require(hashlib.sha256((w.STATE / 'health-policy.json').read_bytes()).hexdigest() == policy_before, 'Policy changed')
    for unit in w.UNITS:
        subprocess.run(['systemctl', 'is-active', '--quiet', unit], check=True, timeout=10)
    ok('Failed native update (non-starting binary) rolled back: manifest verified, data unchanged, services healthy')

    sup = '/usr/local/sbin/urf-config-supervisor'
    r = subprocess.run([sup, 'activation', 'enable'], input='ENABLE RESTART ACTIVATION\n', capture_output=True, text=True, timeout=180)
    require(r.returncode == 0, 'enable failed')
    try:
        for action in ('update', 'uninstall'):
            r = subprocess.run([sys.executable, str(ROOT / 'installer/maintenance.py'), action, '--apply'],
                               input=action.upper() + ' REVIEW VM\n', capture_output=True, text=True, timeout=300)
            require(r.returncode != 0 and 'activation disable' in r.stderr, action + ' not refused while activation enabled')
            for unit in w.UNITS:
                subprocess.run(['systemctl', 'is-active', '--quiet', unit], check=True, timeout=10)
    finally:
        r = subprocess.run([sup, 'activation', 'disable'], capture_output=True, text=True, timeout=180)
    require(r.returncode == 0, 'disable failed')
    require(hashlib.sha256((w.DATA / 'urfd.ini').read_bytes()).hexdigest() == ini_before, 'INI changed')
    ok('Update and uninstall refused while restart activation enabled; services untouched')


if __name__ == '__main__':
    main()
