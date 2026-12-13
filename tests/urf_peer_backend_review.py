"""Offline Admin regressions: run with a built urfd in a private loopback namespace."""
import argparse
import errno
import os
from pathlib import Path
import socket
import struct
import tempfile

from urf_peer_links_smoke import LEFT_ADDRESS, Ini, fixture, port, start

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
        assert listing['peers'] == [
            dict(callsign=cs, address='127.0.0.3', modules='A', port=10017, connected=False)
            for cs in ('URF270', 'URF273', 'URF274', 'URF275')
        ], listing
        for cs in ('URF270', 'URF271', 'URF272', 'URF273'):
            reply = admin('urf_peer_add', callsign=cs, address='127.0.0.3', modules='A', port=10017)
            assert reply.get('message') == 'peer callsign is already listed', reply
            assert target.read_bytes() == original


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


def run(binary, cases):
    scenarios = {
        'access-acl': lambda settings: metadata(settings, binary, with_acl=True),
        'remove-inherited-acl': lambda settings: metadata(settings, binary, with_acl=False),
        'first-loadable': lambda settings: first_loadable(settings, binary),
        'ipv4-only': lambda settings: ipv6(settings, binary, dual_stack=False),
        'dual-stack': lambda settings: ipv6(settings, binary, dual_stack=True),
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
