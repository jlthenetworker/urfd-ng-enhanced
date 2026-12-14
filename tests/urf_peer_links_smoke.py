"""Test real Admin saves and bilateral URF peering with disposable loopback fixtures."""
import argparse
from contextlib import contextmanager, ExitStack
from pathlib import Path
import runpy
import socket
import subprocess
import tempfile
import time

from mmdvm_startup_smoke import Ini, port, request

ROOT = Path(__file__).resolve().parents[1]
LEFT_ADDRESS = '127.0.0.2'
RIGHT_ADDRESS = '127.0.0.3'
EXISTING = b'# Keep this comment and unrelated DCS entry\nDCS999 127.0.0.4 A 30051\n'
BUSY = 'interlink file is busy; retry shortly'


def wait_for(check, hint, seconds=40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.15)
    raise AssertionError(hint)


def peer_rows(admin):
    result = admin('urf_peer_list')
    if result.get('status') == 'ok':
        return result['peers']
    if result.get('message') == BUSY:
        return []
    raise AssertionError('Unexpected peer-list error: ' + str(result.get('message')))


def fixture(data, callsign, address, urf_port, enabled=True):
    data.mkdir()
    generate = runpy.run_path(str(ROOT / 'installer/configure.py'))['generate']
    files = generate(callsign, 'http://127.0.0.1/', modules='AB', protocols=('URF', 'M17'),
                     data_dir=str(data))
    cfg = Ini(interpolation=None)
    cfg.read_string(files['urfd.ini'])
    admin_port, ws_port = port(socket.SOCK_STREAM), port(socket.SOCK_STREAM)
    while ws_port == admin_port:
        ws_port = port(socket.SOCK_STREAM)
    cfg['IP Addresses']['IPv4Binding'] = address
    cfg['IP Addresses']['IPv4External'] = address
    cfg['Admin']['Port'] = str(admin_port)
    cfg['WebSocket']['Port'] = str(ws_port)
    cfg['URF'].update(Port=str(urf_port), Enable=str(enabled).lower())
    cfg['M17']['Port'] = str(port(socket.SOCK_DGRAM))
    cfg['Modules']['ProtocolsB'] = 'M17'
    for name, contents in files.items():
        path = data / name
        path.touch(mode=0o600)
        path.write_text(contents)
    with (data / 'urfd.ini').open('w') as out:
        cfg.write(out)
    (data / 'urfd.interlink').write_bytes(EXISTING)
    return data, admin_port, cfg['Admin']['Password']


@contextmanager
def start(urfd, settings, *, env=None):
    data, admin_port, password = settings
    with (data / 'reflector.log').open('w+') as log:
        service = subprocess.Popen([urfd, data / 'urfd.ini'], cwd=data, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    auth = request(admin_port, cmd='auth', user='admin', **{'password': password})
                    break
                except (ConnectionRefusedError, ConnectionResetError):
                    if service.poll() is not None or time.monotonic() > deadline:
                        log.seek(0)
                        raise AssertionError('Failed to start synthetic reflector\n' + log.read()[-2000:]) from None
                    time.sleep(0.08)
            assert auth['status'] == 'ok', 'Fixture Admin login failed'

            def admin(command, **params):
                return request(admin_port, cmd=command, token=auth['token'], **params)

            yield admin
        finally:
            service.terminate()
            try:
                service.wait(timeout=10)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait()
                raise


def run(urfd):
    with tempfile.TemporaryDirectory(prefix='urf-peer-smoke-') as directory:
        root = Path(directory)
        urf_port = port(socket.SOCK_DGRAM)
        assert 1024 <= urf_port <= 65535
        # Native interlink files accept ports no higher than 49000.
        while urf_port > 49000:
            urf_port = port(socket.SOCK_DGRAM)
        left = fixture(root / 'left', 'URF991', LEFT_ADDRESS, urf_port)
        right = fixture(root / 'right', 'URF992', RIGHT_ADDRESS, urf_port)
        target = left[0] / 'urfd.interlink'
        row = dict(callsign='URF992', address=RIGHT_ADDRESS, modules='A', port=urf_port)
        reciprocal = dict(callsign='URF991', address=LEFT_ADDRESS, modules='A', port=urf_port)
        with ExitStack() as stack:
            admin_left = stack.enter_context(start(urfd, left))
            admin_right = stack.enter_context(start(urfd, right))
            initial = admin_left('urf_peer_list')
            assert initial.get('status') == 'ok', 'Static URF peer management is not available in Admin'
            assert initial['enabled'] is True and initial['modules'] == 'A' and initial['peers'] == []
            denied = request(left[1], cmd='urf_peer_add', **row)
            assert denied.get('status') != 'ok' and target.read_bytes() == EXISTING
            for changes in ({'callsign': 'URF991'}, {'callsign': 'DCS001'}, {'modules': 'B'},
                            {'modules': 'AA'}, {'port': 49001}, {'port': float(urf_port)},
                            {'address': 'http://127.0.0.3/'}, {'address': '127.0.0.3 other'},
                            {'address': '::1'}):
                assert admin_left('urf_peer_add', **(row | changes))['status'] == 'error', changes
                assert target.read_bytes() == EXISTING
            assert admin_left('urf_peer_add', **row)['status'] == 'ok'
            first = admin_left('urf_peer_list')['peers']
            assert any(all(item[key] == value for key, value in row.items()) and not item['connected'] for item in first)
            saved = target.read_bytes()
            assert saved.startswith(EXISTING) and saved.count(b'URF992') == 1
            assert admin_left('urf_peer_add', **row)['status'] == 'error'
            assert target.read_bytes() == saved
            assert admin_right('urf_peer_add', **reciprocal)['status'] == 'ok'

            def both_connected():
                return all(any(peer['callsign'] == expected and peer['connected']
                               for peer in peer_rows(admin))
                           for admin, expected in [(admin_left, 'URF992'), (admin_right, 'URF991')])

            wait_for(both_connected, 'The reciprocally configured loopback reflectors did not peer')
            print('[PASS] Authenticated save, validation, preserved file, and bilateral URF link', flush=True)

        with start(urfd, left) as admin:
            assert any(peer['callsign'] == 'URF992' for peer in admin('urf_peer_list')['peers'])
        with target.open('ab') as handle:
            handle.write(b'URF994\nURF994 127.0.0.4 A 10017\n')
        with start(urfd, left) as admin:
            peers = admin('urf_peer_list')['peers']
            assert any(peer['callsign'] == 'URF994' for peer in peers), 'A bare legacy row must not hide a later usable row'
            assert admin('urf_peer_add', **(row | {'callsign': 'URF994'}))['status'] == 'error'
        off = fixture(root / 'off', 'URF993', LEFT_ADDRESS, urf_port, enabled=False)
        with start(urfd, off) as admin:
            assert admin('urf_peer_list')['enabled'] is False
            assert admin('urf_peer_add', **row)['status'] == 'error'
            assert (off[0] / 'urfd.interlink').read_bytes() == EXISTING
        print('[PASS] Saved peer survives restart; disabled URF does not accept new peers', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('urfd', type=Path)
    run(parser.parse_args().urfd.resolve(strict=True))
