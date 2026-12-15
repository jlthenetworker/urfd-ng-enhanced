"""Compiled Admin regression for the XLX editor and mixed interlink file."""
from contextlib import ExitStack
from hashlib import sha256
from select import select
import socket
import sys
import tempfile
from pathlib import Path

from urf_peer_links_smoke import Ini, fixture, port, request, start


MIXED = (b'# keep\r\nURF992 127.0.0.3 A 10017 URF\r\n'
         b'DCS111 127.0.0.3 A 30051 DCS\r\nM17-QQQ A\r\n'
         b'XLX222\t127.0.0.3 A 10002 XLX # saved\r\n'
         b'DCS333 127.0.0.3 A 10002 XLX\r\n'
         b'BM123 127.0.0.3 A\r\nxlx444 127.0.0.3 A\r\n'
         b'XLX555 127.0.0.3 A\r\nXLX555 127.0.0.4 A\r\n'
         b'XLX666 127.0.0.3 A 30051 DCS\r\n'
         b'XLX801 127.0.0.10 A 55000 XLX\r\n'
         b'XLX802 127.0.0.11 A 10002suffix XLX\r\n'
         b'XLX803 127.0.0.12 AA 10002 XLX\r\n'
         b'XLX804 127.0.0.03 A 10002 XLX\r\n'
         b'XLX805 127.0.0.3 A\xff 10002 XLX\r\n'
         b'XLX-01 127.0.0.5 A 10002 DCS\r\n'
         b'DCS-LONG 127.0.0.6 A xlx\r\n'
         b'DCS-DEFAULT 127.0.0.7 A\r\n'
         b'DCS-TAG 127.0.0.8 A 10002 dcs\r\n'
         b'DCS-DUP 127.0.0.9 A\r\nDCS-DUP 127.0.0.9 A XLX\r\n')


def run(binary, root):
    settings = fixture(root / 'xlx', 'URF991', '127.0.0.2', port(socket.SOCK_DGRAM))
    data, admin_port, _ = settings
    ini = data / 'urfd.ini'
    interlink = data / 'urfd.interlink'
    interlink.write_bytes(MIXED)
    cfg = Ini(interpolation=None)
    cfg.read(ini)
    listener = 20002
    cfg['XLXPeer'].update(Port=str(listener), Callsign='XLX991')
    cfg['Modules']['ProtocolsA'] = 'URF,XLXPeer'
    row = dict(callsign='XLX777', address='127.0.0.3', modules='A', port=listener)

    def save_ini(enabled):
        cfg['XLXPeer']['Enable'] = str(enabled).lower()
        with ini.open('w') as out:
            cfg.write(out)

    save_ini(False)
    with start(binary, settings) as admin:
        result = admin('xlx_peer_list')
        assert result.get('status') == 'ok' and result['enabled'] is False, result
        assert all(p['effective_port'] is None for p in result['peers']), result
        assert admin('xlx_peer_add', **row)['status'] == 'error'
    save_ini(True)
    with ExitStack() as stack:
        def receiver(host, udp_port):
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            sock.bind((host, udp_port))
            sock.settimeout(12)
            return sock

        expected = [receiver(f'127.0.0.{i}', listener) for i in (3, 5, 6, 10, 11, 12)]
        unexpected = [receiver(f'127.0.0.{i}', 10002) for i in (3, 10, 11, 12)] + [receiver('127.0.0.10', 55000)]
        unexpected += [receiver(f'127.0.0.{i}', listener) for i in (7, 8, 9)]
        admin = stack.enter_context(start(binary, settings))
        def listing():
            result = admin('xlx_peer_list')
            assert result['status'] == 'ok' and result['enabled'] is True, result
            assert result['modules'] == 'A' and result['port'] == listener, result
            return {p['callsign']: p for p in result['peers']}

        rows = listing()
        assert rows['XLX222']['port'] == 10002 and rows['XLX222'].get('effective_port') == 20002, rows
        assert rows['XLX801'].get('saved_port') == '55000' and rows['XLX801']['port'] is None, rows['XLX801']
        assert rows['XLX802']['saved_port'] == '10002suffix' and rows['XLX802']['port'] is None
        assert rows['XLX803']['modules'] == 'AA' and rows['XLX804']['address'] == '127.0.0.03'
        assert rows['XLX805']['modules'] == 'A\ufffd'
        assert rows['BM123']['saved_port'] is None and rows['BM123']['port'] is None
        assert set(rows) == {'XLX222', 'DCS333', 'BM123', 'XLX444', 'XLX555', 'XLX666', 'XLX-01', 'DCS-LONG',
                             'XLX801', 'XLX802', 'XLX803', 'XLX804', 'XLX805'}, rows
        assert {cs for cs, peer in rows.items() if 'revision' in peer} == {'XLX222', 'DCS333'}
        for cs in ('XLX801', 'XLX802', 'XLX803', 'XLX804', 'XLX805'):
            # A current file digest must not bypass the writer's row checks.
            revision = sha256(bytes(interlink) + b'\0' + cs.encode() + b'\0' + MIXED).hexdigest()
            for command, payload in [('edit', row | {'callsign': cs}), ('delete', {'callsign': cs, 'confirmed': True})]:
                reply = admin('xlx_peer_' + command, revision=revision, **payload)
                assert reply['status'] == 'error' and 'not an editable static XLX peer' in reply['message'], reply
            assert interlink.read_bytes() == MIXED
        for sock in expected:
            packet, source = sock.recvfrom(256)
            assert packet[:1] == b'L' and source == ('127.0.0.2', listener), (packet, source)
        assert not select(unexpected, [], [], 0.25)[0], 'XLX dialed a saved port or a native DCS route'
        assert [p['callsign'] for p in admin('urf_peer_list')['peers']] == ['URF992']
        for command, payload in [('list', {}), ('add', row), ('edit', row), ('delete', row)]:
            reply = request(admin_port, cmd='xlx_peer_' + command, **payload)
            assert reply['status'] == 'error' and 'auth' in reply['message'].lower(), reply
        for changes in ({'callsign': c} for c in ('URF992', 'XLX991', 'XLX-01', 'XLX', 'XLX123456', 'DCS111', 'XLX555')):
            assert admin('xlx_peer_add', **(row | changes))['status'] == 'error', changes
        for changes in ({'modules': 'B'}, {'modules': 'AA'}, {'address': '::1'}, {'port': listener + 1}):
            assert admin('xlx_peer_add', **(row | changes))['status'] == 'error', changes
        assert interlink.read_bytes() == MIXED
        assert admin('xlx_peer_add', **row)['status'] == 'ok'
        added = f'XLX777 127.0.0.3 A {listener} XLX\r\n'.encode()
        assert interlink.read_bytes() == MIXED + added
        assert admin('xlx_peer_add', **row)['status'] == 'error'
        old = rows['XLX222']
        identity = dict(callsign=old['callsign'], revision=old['revision'])
        changes = dict(address='127.0.0.4', modules='A', port=listener)
        for command, payload in [('edit', changes), ('delete', {'confirmed': True})]:
            result = admin('xlx_peer_' + command, **(identity | payload))
            assert result['status'] == 'error' and 'stale' in result['message'], result
        identity['revision'] = listing()['XLX222']['revision']
        assert admin('xlx_peer_edit', **(identity | changes))['status'] == 'ok'
        edited = MIXED.replace(b'XLX222\t127.0.0.3 A 10002', f'XLX222\t127.0.0.4 A {listener}'.encode())
        assert interlink.read_bytes() == edited + added
        identity['revision'] = listing()['XLX222']['revision']
        assert admin('xlx_peer_delete', **identity)['status'] == 'error'
        assert admin('xlx_peer_delete', **identity, confirmed=True)['status'] == 'ok'
        assert interlink.read_bytes() == b''.join(line for line in edited.splitlines(keepends=True)
                                                  if not line.startswith(b'XLX222')) + added
        assert 'XLX222' not in listing()

    for high_port in (49001, 65535):
        interlink.write_bytes(MIXED)
        cfg['XLXPeer']['Port'] = str(high_port)
        save_ini(True)
        with start(binary, settings) as admin:
            result = admin('xlx_peer_list')
            assert result['enabled'] and result['port'] == high_port, result
            assert result.get('write_blocked') and '49000' in result['write_blocked'], result
            peer = next(p for p in result['peers'] if p['callsign'] == 'XLX222')
            assert peer['port'] == 10002 and peer['effective_port'] == high_port, peer
            identity = dict(callsign=peer['callsign'], revision=peer['revision'])
            for command, payload in [('add', row), ('edit', changes | identity)]:
                reply = admin('xlx_peer_' + command, **(payload | {'port': high_port}))
                assert reply == dict(status='error', message=result['write_blocked']), reply
            assert interlink.read_bytes() == MIXED
            assert admin('xlx_peer_delete', **identity, confirmed=True)['status'] == 'ok'
            assert interlink.read_bytes() == b''.join(line for line in MIXED.splitlines(keepends=True)
                                                      if not line.startswith(b'XLX222'))


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='xlx-peer-smoke-') as directory:
        run(Path(sys.argv[1]).resolve(), Path(directory))
    print('XLX Peer Links Admin smoke passed')
