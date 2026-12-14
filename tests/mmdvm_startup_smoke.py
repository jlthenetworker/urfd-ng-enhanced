"""Loopback-only MMDVM startup regression; pass paths to freshly built urfd and inicheck.

Uses no installed configuration, services, registered IDs, device access or external network.
"""

import argparse
import configparser
import hashlib
import json
from pathlib import Path
import runpy
import socket
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = '127.0.0.1'


class Ini(configparser.ConfigParser):
    def optionxform(self, optionstr):
        return optionstr


def port(kind):
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


def request(admin_port, **payload):
    with socket.create_connection((LOOPBACK, admin_port), timeout=2) as sock:
        sock.sendall((json.dumps(payload) + '\n').encode())
        with sock.makefile('rb') as response:
            return json.loads(response.readline(1048576))


def login(sock, dmr_port, dmr_id, password):
    sock.connect((LOOPBACK, dmr_port))
    sock.settimeout(2)
    wire_id = dmr_id.to_bytes(4, 'big')
    sock.send(b'RPTL' + wire_id)
    challenge = sock.recv(256)
    assert len(challenge) == 10 and challenge.startswith(b'RPTACK'), challenge
    digest = hashlib.sha256(challenge[6:] + password.encode()).digest()
    sock.send(b'RPTK' + wire_id + digest)
    return sock.recv(256)


def scenario(urfd, checker, module, closed=False, private=False, mapped_tg9=False, no_safe_tg=False):
    generate = runpy.run_path(str(ROOT / 'installer/configure.py'))['generate']
    with tempfile.TemporaryDirectory(prefix='mmdvm-smoke-') as tmp:
        state = Path(tmp)
        options = generate('URF999', 'http://127.0.0.1/', modules='AB', protocols=('MMDVM', 'M17'),
                           data_dir=tmp, mmdvm_default_module=module, mmdvm_require_auth=private)
        config = Ini(interpolation=None)
        config.read_string(options['urfd.ini'])
        # Exercise routing against the synthetic ID file without a network lookup.
        config['DMR ID DB']['Mode'] = 'file'
        admin_port, ws_port = port(socket.SOCK_STREAM), port(socket.SOCK_STREAM)
        while ws_port == admin_port:
            ws_port = port(socket.SOCK_STREAM)
        dmr_port, m17_port = port(socket.SOCK_DGRAM), port(socket.SOCK_DGRAM)
        while m17_port == dmr_port:
            m17_port = port(socket.SOCK_DGRAM)
        config['Admin']['Port'] = str(admin_port)
        config['WebSocket']['Port'] = str(ws_port)
        config['MMDVM']['Port'] = str(dmr_port)
        config['M17']['Port'] = str(m17_port)
        if closed:
            config['Modules']['ProtocolsB'] = 'M17'
        if mapped_tg9:
            config['MMDVM']['TG9'] = 'A,TS2'
            config['MMDVM']['TG22'] = 'B,TS2'
        if no_safe_tg:
            config['MMDVM']['TG9'] = 'A,TS2'
            config['MMDVM']['TG4002'] = 'A,TS2'
        if private:
            config['MMDVM']['1234567'] = 'fixture-password'
        options['dmrid.dat'] = '1234567;N0AAA\n1234568;N0AAB\n'
        for name, contents in options.items():
            (state / name).touch(mode=0o600)
            (state / name).write_text(contents)
        ini = state / 'urfd.ini'
        with ini.open('w') as handle:
            config.write(handle)
        subprocess.run([checker, '-q', ini], check=True, capture_output=True, timeout=5)
        invalid = state / 'invalid.ini'
        invalid.write_text(ini.read_text().replace('AutoLinkModule = B', 'AutoLinkModule = Z'))
        if module == 'B':
            check = subprocess.run([checker, '-q', invalid], capture_output=True, timeout=5, text=True)
            assert check.returncode != 0 and 'AutoLinkModule' in check.stderr, check.stderr
        with (state / 'run.log').open('w+') as log:
            with subprocess.Popen([urfd, ini], cwd=state, stdout=log, stderr=subprocess.STDOUT) as service:
                try:
                    deadline = time.monotonic() + 10
                    while True:
                        try:
                            auth = request(admin_port, cmd='auth', user='admin', password=config['Admin']['Password'])
                            break
                        except ConnectionRefusedError:
                            if service.poll() is not None or time.monotonic() >= deadline:
                                log.seek(0)
                                raise RuntimeError('Fixture did not start: ' + log.read()[-4000:]) from None
                            time.sleep(0.05)
                    assert auth['status'] == 'ok' and auth.get('token'), 'fixture admin login failed'
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as hotspot:
                        password = 'fixture-password' if private else 'local-client-placeholder'
                        assert login(hotspot, dmr_port, 1234567, password) == b'RPTACK', 'hotspot login failed'
                        response = request(admin_port, cmd='mmdvm_peer_list', token=auth['token'])
                        assert response['status'] == 'ok' and len(response['peers']) == 1
                        peer = response['peers'][0]
                        expected = None if closed or module == 'none' or no_safe_tg else module
                        assert peer.get('ts2_dynamic') == expected, (expected, peer)
                        assert peer.get('ts2') == expected, (expected, peer)
                        if expected:
                            # A normal hotspot can supply a static subscription to another module.
                            # A subsequent login from a new UDP port must preserve the slot state.
                            hotspot.send(b'RPTO' + (1234567).to_bytes(4, 'big') + b'TS2=4001')
                            assert hotspot.recv(256) == b'RPTACK'
                            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rebound:
                                assert login(rebound, dmr_port, 1234567, password) == b'RPTACK'
                                peers = request(admin_port, cmd='mmdvm_peer_list', token=auth['token'])['peers']
                                assert len(peers) == 1 and 'A' in peers[0]['ts2'], peers
                finally:
                    if service.poll() is None:
                        service.terminate()
                        try:
                            service.wait(timeout=8)
                        except subprocess.TimeoutExpired:
                            service.kill()
                            service.wait()
                            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('urfd', type=Path)
    parser.add_argument('inicheck', type=Path)
    args = parser.parse_args()
    urfd, checker = args.urfd.resolve(strict=True), args.inicheck.resolve(strict=True)
    for module, options in [('B', {}), ('none', {}), ('B', {'closed': True}),
                            ('B', {'private': True}), ('B', {'mapped_tg9': True}),
                            ('B', {'no_safe_tg': True})]:
        scenario(urfd, checker, module, **options)
        print(f'Passed loopback startup: module={module}; {options or "public defaults"}')


if __name__ == '__main__':
    main()
