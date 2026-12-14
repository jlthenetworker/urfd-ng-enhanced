"""Offline Admin regressions: run with a built urfd in a private loopback namespace."""
import argparse
import errno
import hashlib
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile

from urf_peer_links_smoke import request, LEFT_ADDRESS, Ini, fixture, port, start, wait_for

ACCESS_ACL = 'system.posix_acl_access'
DEFAULT_ACL = 'system.posix_acl_default'


def acl_bytes(named_permissions, mask):
    # Linux POSIX ACL xattr: version 2 followed by user_obj, named user,
    # group_obj, mask, and other; only the named entry needs an ID.
    undefined = 0xffffffff
    entries = [(1, 6, undefined), (2, named_permissions, os.getuid()),
               (4, 0, undefined), (16, mask, undefined), (32, 0, undefined)]
    return struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)


def access_acl(path):
    try:
        return os.getxattr(path, ACCESS_ACL)
    except OSError as error:
        if error.errno != errno.ENODATA:
            raise
        return None


def assert_metadata_preserved(settings, admin, before, original_acl):
    target = settings[0] / 'urfd.interlink'
    original = target.read_bytes()
    reply = admin('urf_peer_add', callsign='URF270', address='127.0.0.3', modules='A', port=10017)
    assert reply['status'] == 'ok', reply
    after = target.stat()
    assert after.st_ino != before.st_ino, 'Save did not atomically replace the interlink file'
    assert (after.st_uid, after.st_gid, after.st_mode) == (before.st_uid, before.st_gid, before.st_mode)
    assert access_acl(target) == original_acl, 'Atomic save changed the POSIX access ACL'
    assert target.read_bytes() == original + b'URF270 127.0.0.3 A 10017 URF\n'
    assert not list(settings[0].glob('*.urfd-tmp-*'))


def metadata(settings, binary, with_acl):
    directory, *_ = settings
    target = directory / 'urfd.interlink'
    target.chmod(0o660)
    os.setxattr(directory, DEFAULT_ACL, acl_bytes(6, 6))
    if with_acl:
        os.setxattr(target, ACCESS_ACL, acl_bytes(4, 4))
    original_acl = access_acl(target)
    assert (original_acl is not None) == with_acl
    before = target.stat()
    with start(binary, settings) as admin:
        assert_metadata_preserved(settings, admin, before, original_acl)


def first_loadable(settings, binary):
    target = settings[0] / 'urfd.interlink'
    original = (b'URF270\nurF270 127.0.0.3 A 10017\nURF270 127.0.0.4 A 10017\n'
                b'URF271 127.0.0.4 A XLX\nURF271 127.0.0.3 A 10017\nURF272\n'
                b'URF273 A\nURF273 127.0.0.3 A 999 URF\n'
                b'URF274 127.0.0.3 A 10017 # primary\nURF275 127.0.0.3 A #backup\n')
    target.write_bytes(original)
    with start(binary, settings) as admin:
        listing = admin('urf_peer_list')
        assert listing['status'] == 'ok', listing
        assert [{k: v for k, v in row.items() if k != 'revision'} for row in listing['peers']] == [
            dict(callsign=cs, address='127.0.0.3', modules='A', port=10017, connected=False)
            for cs in ('URF270', 'URF273', 'URF274', 'URF275')
        ], listing
        for cs in ('URF270', 'URF271', 'URF272', 'URF273'):
            reply = admin('urf_peer_add', callsign=cs, address='127.0.0.3', modules='A', port=10017)
            assert reply.get('message') == 'peer callsign is already listed', reply
            assert target.read_bytes() == original
        assert {row['callsign'] for row in listing['peers'] if row.get('revision')} == {'URF274', 'URF275'}


def ipv6(settings, binary, dual_stack):
    directory, *_ = settings
    if dual_stack:
        path = directory / 'urfd.ini'
        config = Ini(interpolation=None)
        config.read(path)
        config['IP Addresses'].update(IPv6Binding='::1', IPv6External='::1')
        with path.open('w') as stream:
            config.write(stream)
    target = directory / 'urfd.interlink'
    original = target.read_bytes()
    with start(binary, settings) as admin:
        for cs, address in [('URF270', '::1'), ('URF271', '::ffff:127.0.0.3')]:
            reply = admin('urf_peer_add', callsign=cs, address=address, modules='A', port=10017)
            if address.startswith('::ffff:'):
                assert reply['status'] == 'error' and 'plain IPv4' in reply['message'], reply
            elif dual_stack:
                assert reply['status'] == 'ok', reply
            else:
                assert reply['status'] == 'error' and 'IPv6' in reply['message'], reply
                assert target.read_bytes() == original
        if dual_stack:
            assert target.read_bytes() == original + b'URF270 ::1 A 10017 URF\n'
        else:
            assert target.read_bytes() == original


def legacy_identity(settings, binary):
    target = settings[0] / 'urfd.interlink'
    udp = port(socket.SOCK_DGRAM)
    while udp > 49000:
        udp = port(socket.SOCK_DGRAM)
    original = (f'urF278 127.0.0.3 A {udp} URF\n'
                f'URF279 127.0.0.3 A {udp} urf\n'
                f'URF280 127.0.0.3 A {udp} XLX\n'
                f'URF281 127.0.0.3 A {udp}\n').encode()
    target.write_bytes(original)
    log = target.parent / 'reflector.log'
    with start(binary, settings) as admin:
        # Exercise the real native loader and outbound URF loop, not the Admin parser.
        for cs in ('URF278', 'URF279', 'URF280', 'URF281'):
            wait_for(lambda: f'Sent connect packet to URF peer {cs} @' in log.read_text(),
                     f'Native URF did not load and use {cs}')
        rows = admin('urf_peer_list')['peers']
        assert [r['callsign'] for r in rows if r.get('revision')] == ['URF281'], rows
        for cs in ('URF278', 'URF279', 'URF280'):
            revision = hashlib.sha256(os.fsencode(target) + b'\0' + cs.encode() + b'\0' + original).hexdigest()
            identity = dict(callsign=cs, revision=revision)
            for command, payload in (
                ('urf_peer_delete', dict(confirmed=True)),
                ('urf_peer_edit', dict(address='127.0.0.4', modules='A', port=udp)),
            ):
                reply = admin(command, **identity, **payload)
                assert reply['status'] == 'error' and 'not an editable static URF peer' in reply['message'], reply
            assert target.read_bytes() == original


def save_conflict(settings, binary, mode):
    data = settings[0]
    target = data / 'urfd.interlink'
    original = b'URF270 127.0.0.3 A 10017 URF\n'
    target.write_bytes(original)
    if mode == 'retarget':
        target.rename(data / 'first')
        os.link(data / 'first', data / 'second')
        target.symlink_to('first')
        (data / 'new-link').symlink_to('second')
    injector = data / 'conflict.so'
    subprocess.run(['cc', '-shared', '-fPIC', '-o', injector,
                    Path(__file__).with_name('urf_peer_save_conflicts.c'), '-ldl'], check=True)
    env = dict(os.environ, LD_PRELOAD=str(injector), URF_PEER_TEST_CONFLICT=mode)
    with start(binary, settings, env=env) as admin:
        row, = admin('urf_peer_list')['peers']
        result = admin('urf_peer_delete', callsign=row['callsign'], revision=row['revision'], confirmed=True)
        assert result['status'] == 'error' and 'cannot safely replace' in result['message'], result
        assert not list(data.glob('*.urfd-tmp-*'))
        if mode == 'retarget':
            assert os.readlink(target) == 'second'
            assert (data / 'first').read_bytes() == target.read_bytes() == original
        else:
            assert target.read_bytes() == b'# external edit\n'


def mutate_saved_row(settings, binary):
    target = settings[0] / 'urfd.interlink'
    head = b'# preserved\r\nXLX997 127.0.0.9 A 10002 XLX\r\n'
    tail = b'URF276 A\n# no final newline'
    original = head + b' URF270\t127.0.0.3 a 10017#tag URF # keep this\r\n' + tail
    edited = head + b' URF270\t127.0.0.4 A 10018#tag URF # keep this\r\n' + tail
    target.write_bytes(original)
    target.chmod(0o660)
    os.setxattr(target, ACCESS_ACL, acl_bytes(4, 4))
    os.setxattr(settings[0], DEFAULT_ACL, acl_bytes(6, 6))
    before, acl = target.stat(), access_acl(target)

    def preserved(previous, expected):
        after = target.stat()
        assert after.st_ino != previous.st_ino
        assert (after.st_uid, after.st_gid, after.st_mode) == (before.st_uid, before.st_gid, before.st_mode)
        assert access_acl(target) == acl
        assert target.read_bytes() == expected
        assert not list(target.parent.glob('*.urfd-tmp-*'))
        return after

    with start(binary, settings) as admin:
        def list_rows():
            reply = admin('urf_peer_list')
            assert reply['status'] == 'ok', reply
            return reply['peers']

        row, = list_rows()
        identity = dict(callsign='URF270', revision=row.get('revision', 'missing'))
        changes = dict(identity, address='127.0.0.4', modules='A', port=10018)
        for command, payload in (('urf_peer_edit', changes), ('urf_peer_delete', identity | {'confirmed': True})):
            denied = request(settings[1], cmd=command, **payload)
            assert denied['status'] != 'ok' and target.read_bytes() == original, denied
        reply = admin('urf_peer_edit', **changes)
        assert reply['status'] == 'ok', reply
        after = preserved(before, edited)
        row, = list_rows()
        assert (row['address'], row['modules'], row['port']) == ('127.0.0.4', 'A', 10018)
        current = dict(identity, revision=row['revision'])
        for command, data, reason in (
            ('urf_peer_edit', changes, 'stale'),
            ('urf_peer_delete', identity | {'confirmed': True}, 'stale'),
            ('urf_peer_delete', current, 'confirm'),
            ('urf_peer_edit', changes | current | {'address': '::1'}, 'IPv6'),
            ('urf_peer_edit', changes | current | {'modules': 'Z'}, 'modules'),
            ('urf_peer_edit', changes | current | {'port': 49001}, 'port'),
        ):
            reply = admin(command, **data)
            assert reply['status'] == 'error' and reason in reply['message'], reply
            assert target.read_bytes() == edited and target.stat().st_ino == after.st_ino

        duplicate = b'URF270 A\n' + edited
        target.write_bytes(duplicate)
        row, = list_rows()
        assert not row.get('revision'), row
        reply = admin('urf_peer_delete', **current, confirmed=True)
        assert reply['status'] == 'error' and 'ambiguous' in reply['message'], reply
        assert target.read_bytes() == duplicate

        target.write_bytes(edited)
        row, = list_rows()
        current['revision'] = row['revision']
        reply = admin('urf_peer_delete', **current, confirmed=True)
        assert reply['status'] == 'ok', reply
        preserved(after, head + tail)
        assert not list_rows()
        assert admin('urf_peer_delete', **current, confirmed=True)['status'] == 'error'

        legacy = head + b'URF270 127.0.0.3 A # note'
        target.write_bytes(legacy)
        row, = list_rows()
        reply = admin('urf_peer_edit', **(changes | {'revision': row['revision']}))
        assert reply['status'] == 'ok', reply
        assert target.read_bytes() == head + b'URF270 127.0.0.4 A 10018 # note'
    with start(binary, settings) as admin:
        row, = admin('urf_peer_list')['peers']
        assert row['address'] == '127.0.0.4' and row['port'] == 10018


def run(binary, cases):
    scenarios = {
        'access-acl': lambda settings: metadata(settings, binary, with_acl=True),
        'remove-inherited-acl': lambda settings: metadata(settings, binary, with_acl=False),
        'first-loadable': lambda settings: first_loadable(settings, binary),
        'ipv4-only': lambda settings: ipv6(settings, binary, dual_stack=False),
        'dual-stack': lambda settings: ipv6(settings, binary, dual_stack=True),
        'mutate-saved-row': lambda settings: mutate_saved_row(settings, binary),
        'legacy-identity': lambda settings: legacy_identity(settings, binary),
        'external-write': lambda settings: save_conflict(settings, binary, 'write'),
        'symlink-retarget': lambda settings: save_conflict(settings, binary, 'retarget'),
    }
    with tempfile.TemporaryDirectory(prefix='urf-peer-backend-review-') as directory:
        for case in cases or scenarios:
            udp = port(socket.SOCK_DGRAM)
            while udp > 49000:
                udp = port(socket.SOCK_DGRAM)
            settings = fixture(Path(directory) / case, 'URF991', LEFT_ADDRESS, udp)
            scenarios[case](settings)
            print(f'[PASS] {case}', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('urfd', type=Path)
    parser.add_argument('cases', nargs='*')
    args = parser.parse_args()
    run(args.urfd.resolve(strict=True), args.cases)
