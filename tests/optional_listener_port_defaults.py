#!/usr/bin/env python3
"""Regression for issue #49: enabling an optional listener in an installer INI.

The supported installer writes optional sections such as [XLXPeer] with only
``Enable = false``.  Turning Enable on (from Admin or by hand) must not make the
configuration checker reject the file just because the documented default Port
line is absent.

Usage: optional_listener_port_defaults.py [path-to-inicheck]
(default: source/reflector/inicheck, built by the CI make line)
"""
import os
import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'installer'))
import configure  # noqa: E402

INICHECK = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'source/reflector/inicheck')

# Section -> documented default port used by the reflector parser.
OPTIONAL_PORTS = {'XLXPeer': 10002}


def set_enable(text, section, value):
    pattern = re.compile(r'(^\[' + re.escape(section) + r'\]\n(?:(?!\[).*\n)*?)Enable = \w+', re.M)
    new, count = pattern.subn(r'\g<1>Enable = ' + value, text, count=1)
    assert count == 1, f'[{section}] Enable not found'
    return new


def section_body(text, section):
    match = re.search(r'^\[' + re.escape(section) + r'\]\n((?:(?!\[).*\n?)*)', text, re.M)
    assert match, f'[{section}] missing'
    return match.group(1)


def run_check(directory, name, text):
    path = pathlib.Path(directory) / name
    path.write_text(text)
    os.chmod(path, 0o600)
    return subprocess.run([str(INICHECK), '-q', str(path)], capture_output=True, text=True, timeout=30)


def main():
    if not INICHECK.is_file():
        if len(sys.argv) > 1:
            print(f'FAIL: inicheck not found at {INICHECK}')
            return 1
        print(f'SKIP: inicheck not built at {INICHECK}')
        return 0
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        files = configure.generate('URF999', 'http://example.invalid/', modules='AD', protocols=('M17', 'URF'),
                                   data_dir=tmp, admin_password='Example-password-1')
        for name, body in files.items():
            if name != 'urfd.ini':
                (pathlib.Path(tmp) / name).write_text(body)
        base = files['urfd.ini']
        result = run_check(tmp, 'base.ini', base)
        if result.returncode != 0:
            failures.append(f'baseline installer INI rejected: {result.stdout}{result.stderr}')
        for section, port in OPTIONAL_PORTS.items():
            # A newly generated installer INI records the documented default port.
            if not re.search(r'^Port = ' + str(port) + r'$', section_body(base, section), re.M):
                failures.append(f'installer [{section}] does not record Port = {port}')
            # Existing installer INIs written before the fix have no Port line.
            legacy = re.sub(r'(^\[' + section + r'\]\n(?:(?!\[).*\n)*?)Port = \d+\n', r'\1', base, count=1, flags=re.M)
            assert 'Port' not in section_body(legacy, section)
            for label, text in (('current', base), ('legacy-no-port', legacy)):
                enabled = set_enable(text, section, 'true')
                result = run_check(tmp, f'{section}-{label}.ini', enabled)
                if result.returncode != 0:
                    failures.append(f'[{section}] Enable = true rejected ({label}): {result.stdout}{result.stderr}'.strip())
            # An explicit out-of-range port is still reported, not silently defaulted.
            bad = set_enable(re.sub(r'(^\[' + section + r'\]\n)', r'\1Port = 80\n', legacy, count=1, flags=re.M), section, 'true')
            result = run_check(tmp, f'{section}-bad.ini', bad)
            if f'{section} Port' not in (result.stdout + result.stderr):
                failures.append(f'[{section}] out-of-range Port not reported: {result.stdout}{result.stderr}'.strip())
    for failure in failures:
        print('FAIL:', failure)
    if failures:
        return 1
    print(f'PASS: optional listener port defaults ({", ".join(OPTIONAL_PORTS)})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
